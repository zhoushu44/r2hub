#!/usr/bin/env python3
"""
桶速度 A/B 对照基准
------------------
目的：判断「不同桶（=不同 Cloudflare 账号/zone）的下载速度」是否真的有差异，
      还是差异全部来自测量噪声。

方法：
  - 多个 host 交叉取样（A,B,C,A,B,C...），抵消时间漂移
  - 每个 host 取 N 个样本，计算 median / mean / stdev / CV
  - 用「组内方差 vs 组间方差」判定：组间差异是否显著
"""
import socket, ssl, time, statistics, sys, json

FORCE_V4 = '--ipv6' not in sys.argv

if FORCE_V4:
    _orig = socket.getaddrinfo
    socket.getaddrinfo = lambda h, p, f=0, t=0, pr=0, fl=0: _orig(h, p, socket.AF_INET, t, pr, fl)

TARGETS = {
    'quotaclick': 'https://img.quotaclick.de5.net/images/20261204/1a23fa039ac84232fa5.png',
    '32dxkryyt6': 'https://img.32dxkryyt6.de5.net/images/20261204/1a23fa142173165b5e1.png',
}
ROUNDS = 10
CHUNK = 65536


def fetch(url):
    """返回 (bytes, seconds, ttfb) ；不落盘，纯测速"""
    import http.client
    from urllib.parse import urlparse
    u = urlparse(url)
    conn = http.client.HTTPSConnection(u.netloc, timeout=60)
    t0 = time.time()
    try:
        conn.request('GET', u.path, headers={'User-Agent': 'bench/1.0', 'Accept-Encoding': 'identity'})
        r = conn.getresponse()
        ttfb = time.time() - t0
        n = 0
        while True:
            b = r.read(CHUNK)
            if not b:
                break
            n += len(b)
        el = time.time() - t0
        return n, el, ttfb
    finally:
        conn.close()


def main():
    print(f'目标: {len(TARGETS)} 个 host × {ROUNDS} 轮 交叉取样   IPv4={FORCE_V4}\n')
    samples = {k: [] for k in TARGETS}
    ttfbs = {k: [] for k in TARGETS}

    # 预热：让 CF 边缘缓存命中，排除首次回源干扰
    print('预热中...')
    for k, u in TARGETS.items():
        try:
            fetch(u)
            print(f'  {k} ok')
        except Exception as e:
            print(f'  {k} 预热失败: {e}')

    print('\n轮次  ' + '  '.join(f'{k:>14}' for k in TARGETS))
    for i in range(1, ROUNDS + 1):
        line = f'{i:>3}   '
        for k, u in TARGETS.items():
            try:
                n, el, ttfb = fetch(u)
                kbps = n / 1024 / el
                samples[k].append(kbps)
                ttfbs[k].append(ttfb * 1000)
                line += f'{kbps:>10.0f}KB/s  '
            except Exception as e:
                line += f'{"ERR":>14}  '
                print(f'   {k} 失败: {e}')
        print(line, flush=True)

    print('\n' + '=' * 68)
    print(f'{"host":<14}{"median":>10}{"mean":>10}{"stdev":>10}{"CV%":>8}{"min":>9}{"max":>9}')
    print('-' * 68)
    stats = {}
    for k, v in samples.items():
        if not v:
            continue
        m = statistics.median(v)
        mu = statistics.mean(v)
        sd = statistics.stdev(v) if len(v) > 1 else 0
        cv = sd / mu * 100 if mu else 0
        stats[k] = dict(median=m, mean=mu, stdev=sd, cv=cv, n=len(v),
                        min=min(v), max=max(v))
        print(f'{k:<14}{m:>10.0f}{mu:>10.0f}{sd:>10.0f}{cv:>8.1f}{min(v):>9.0f}{max(v):>9.0f}')

    # ---- 显著性判断：组间差异是否大于组内噪声 ----
    if len(stats) >= 2:
        meds = [s['median'] for s in stats.values()]
        within = statistics.mean([s['stdev'] for s in stats.values()])
        between = max(meds) - min(meds)
        print('\n' + '=' * 68)
        print(f'组间中位数差 (max-min) : {between:.0f} KB/s')
        print(f'组内平均标准差         : {within:.0f} KB/s')
        ratio = between / within if within else float("inf")
        print(f'信噪比 = 组间差/组内噪声: {ratio:.2f}')
        if ratio < 1:
            print('→ 判断：组间差异 < 组内噪声，**各桶速度不可区分（统计上一致）**')
        elif ratio < 2:
            print('→ 判断：差异微弱，接近噪声水平，**排序意义不大**')
        else:
            print('→ 判断：差异显著，**按速排序有实际收益**')

        # 计算每个 host 相对全场中位数的偏差
        allmed = statistics.median(meds)
        print('\n各 host 相对中位数的偏差:')
        for k, s in stats.items():
            d = (s['median'] - allmed) / allmed * 100 if allmed else 0
            print(f'  {k:<14} {d:+6.1f}%')

    json.dump({k: {'median': round(s['median'],1), 'cv': round(s['cv'],1)}
               for k, s in stats.items()},
              open('bench_result.json', 'w'), indent=2)
    print('\n已保存 bench_result.json')


if __name__ == '__main__':
    main()
