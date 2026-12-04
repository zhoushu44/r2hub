#!/usr/bin/env python3
"""
稳下载器 —— 针对「跨境图床 + Cloudflare anycast + 不稳出口」场景
特性:
  1. 强制 IPv4（绕开 IPv6 半通黑洞）
  2. Range 断点续传（服务器已支持 206，重试不从头来）
  3. 低速熔断（连续 N 秒低于阈值就断开重连，而不是死等）
  4. 指数退避重试
  5. 记录 CF-RAY 机房，便于判断出口落在哪个 PoP
  6. 下载后校验字节数

用法:
  python robust_dl.py <url> [--out 目录] [--retries 5] [--ipv4] [--min-speed 30]
"""
import os
import re
import sys
import time
import socket
import argparse
import http.client
from urllib.parse import urlparse, unquote

# ---------- 强制 IPv4 ----------
def force_ipv4():
    _orig = socket.getaddrinfo
    def _v4(host, port, family=0, type=0, proto=0, flags=0):
        return _orig(host, port, socket.AF_INET, type, proto, flags)
    socket.getaddrinfo = _v4

CHUNK = 64 * 1024

def human(n):
    for u in ('B', 'KB', 'MB', 'GB'):
        if n < 1024:
            return f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.1f}TB"

def make_conn(scheme, host, timeout):
    """按 scheme 选 http/https，方便本地自测（http://127.0.0.1:port/f/...）"""
    cls = http.client.HTTPSConnection if scheme == 'https' else http.client.HTTPConnection
    return cls(host, timeout=timeout)


def head_meta(scheme, host, path, timeout, ipv4):
    """拿 Content-Length 与 CF-RAY，同时确认可达"""
    conn = make_conn(scheme, host, timeout)
    try:
        conn.request('HEAD', path, headers={'User-Agent': 'Mozilla/5.0'})
        r = conn.getresponse()
        r.read()
        return {
            'status': r.status,
            'length': int(r.getheader('Content-Length') or 0),
            'ranges': r.getheader('Accept-Ranges'),
            'ray': r.getheader('CF-RAY') or '',
            'cache': r.getheader('cf-cache-status') or '',
        }
    finally:
        conn.close()

def try_download(scheme, host, path, part, timeout, min_speed, log):
    """单次尝试；支持从 part 已有字节续传"""
    have = os.path.getsize(part) if os.path.exists(part) else 0
    headers = {'User-Agent': 'Mozilla/5.0', 'Accept': '*/*'}
    if have:
        headers['Range'] = f'bytes={have}-'

    conn = make_conn(scheme, host, timeout)
    try:
        conn.request('GET', path, headers=headers)
        r = conn.getresponse()

        total = None
        cr = r.getheader('Content-Range')
        if r.status == 206 and cr:
            m = re.search(r'/(\d+)', cr)
            if m:
                total = int(m.group(1))
            mode = 'ab'
        elif r.status == 200:
            have = 0                 # 服务器忽略了 Range，从头来
            mode = 'wb'
            total = int(r.getheader('Content-Length') or 0)
        else:
            raise RuntimeError(f'HTTP {r.status}')

        ray = r.getheader('CF-RAY') or '-'
        colo = ray.rsplit('-', 1)[-1] if '-' in ray else '?'
        log(f'  HTTP {r.status}  start@{have}  total={human(total or 0)}  colo={colo}')

        got = have
        t0 = time.time()
        last_t = t0
        last_got = got
        with open(part, mode) as f:
            while True:
                buf = r.read(CHUNK)
                if not buf:
                    break
                f.write(buf)
                got += len(buf)

                now = time.time()
                if now - last_t >= 3.0:
                    inst = (got - last_got) / (now - last_t)   # bytes/s
                    if inst < min_speed * 1024:               # min_speed 单位 KB/s
                        raise RuntimeError(
                            f'低速熔断: 最近 {now-last_t:.0f}s 速度 {human(inst)}/s '
                            f'< 阈值 {min_speed}KB/s（已存 {human(got)}，下次续传）')
                    last_t, last_got = now, got

        el = time.time() - t0
        sess = got - have
        log(f'  完成 本次 {human(sess)} / 用时 {el:.1f}s / '
            f'{human(sess/el if el else 0)}/s / 累计 {human(got)}')
        return got, total

    finally:
        try:
            conn.close()
        except Exception:
            pass

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('url')
    ap.add_argument('--out', default='.')
    ap.add_argument('--retries', type=int, default=5)
    ap.add_argument('--timeout', type=float, default=30)
    ap.add_argument('--min-speed', type=float, default=30,
                    help='KB/s 下限，连续 3 秒低于它即断开重连（默认 30）')
    ap.add_argument('--ipv4', action='store_true', default=True)
    a = ap.parse_args()

    if a.ipv4:
        force_ipv4()

    u = urlparse(a.url)
    host, path = u.netloc, u.path + (('?' + u.query) if u.query else '')
    os.makedirs(a.out, exist_ok=True)
    name = unquote(os.path.basename(u.path)) or 'download.bin'
    final = os.path.join(a.out, name)
    part = final + '.part'

    def log(m):
        print(m, flush=True)

    log(f'目标: {host}{path}')
    log(f'本地: {final}')

    meta = head_meta(u.scheme, host, path, a.timeout, a.ipv4)
    colo = meta['ray'].rsplit('-', 1)[-1] if '-' in meta['ray'] else '?'
    log(f'HEAD {meta["status"]} | {human(meta["length"])} | '
        f'ranges={meta["ranges"]} | cache={meta["cache"]} | colo={colo}')

    if os.path.exists(final) and os.path.getsize(final) == meta['length']:
        log('已存在且大小一致，跳过')
        return 0

    for i in range(1, a.retries + 1):
        log(f'--- 第 {i}/{a.retries} 次 ---')
        try:
            got, total = try_download(u.scheme, host, path, part, a.timeout, a.min_speed, log)
            if total and got == total:
                os.replace(part, final)
                log(f'✅ 成功: {final} ({human(got)})')
                return 0
            raise RuntimeError(f'大小不符 {got}/{total}')
        except Exception as e:
            log(f'  ❌ {e}')
            wait = min(2 ** i, 30)
            if i < a.retries:
                log(f'  {wait}s 后重试（将从已有 {human(os.path.getsize(part) if os.path.exists(part) else 0)} 处续传）')
                time.sleep(wait)

    log('全部重试失败')
    return 1

if __name__ == '__main__':
    sys.exit(main())

