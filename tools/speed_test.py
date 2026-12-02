"""speed_test.py — real-world upload/download speed measurement against production r2hub.
Measures: r2hub upload latency (server->R2), presign direct PUT, public download via CF edge.
Run inside r2tools:py --network host.
"""
import hashlib
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8100"
PUB = "https://img.32dxkryyt6.de5.net"
H = {"Authorization": "Bearer zs1236547"}
UA = {"User-Agent": "Mozilla/5.0 Chrome/131.0"}

results = []


def multipart(content):
    b = "----x9"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"sp.png\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode() + content + (f"\r\n--{b}--\r\n").encode()
    return body, f"multipart/form-data; boundary={b}"


def req(method, url, data=None, headers=None, timeout=120):
    h = {"User-Agent": UA["User-Agent"], **(headers or {})}
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def trial(size_kb, n=5):
    """One size: n uploads (multipart via r2hub), n downloads (CF edge). Returns dict."""
    up_t, dl_t, dl_mb = [], [], []
    keys = []
    payload = os.urandom(size_kb * 1024)
    sha = hashlib.sha256(payload).hexdigest()
    body, ct = multipart(payload)
    for _ in range(n):
        t0 = time.time()
        s, b = req("POST", f"{BASE}/upload", body, {**H, "Content-Type": ct})
        up_t.append(time.time() - t0)
        assert s == 200, b[:120]
        j = json.loads(b)
        keys.append(j)
    # fresh connection downloads
    for k in keys:
        t0 = time.time()
        s, data = req("GET", f"{PUB}/{k['key']}")
        dl = time.time() - t0
        assert s == 200 and hashlib.sha256(data).hexdigest() == sha, (s, len(data))
        dl_t.append(dl)
        dl_mb.append(size_kb / 1024 / dl)
        # delete to keep bucket clean (delete is free)
        req("DELETE", f"{BASE}/api/images/{k['id']}", None, H)
    return {
        "size_kb": size_kb,
        "up_avg": statistics.mean(up_t), "up_p50": statistics.median(up_t), "up_max": max(up_t),
        "dl_avg": statistics.mean(dl_t), "dl_p50": statistics.median(dl_t),
        "dl_mbps_avg": statistics.mean(dl_mb), "dl_mbps_max": max(dl_mb),
    }


print(f"{'size':>10} | {'up avg':>7} {'p50':>7} {'max':>7} | {'dl avg':>7} {'p50':>7} | {'dl MB/s avg':>11} {'max':>7}")
print("-" * 84)
for kb in (32, 128, 512, 2048, 8192):
    r = trial(kb)
    results.append(r)
    print(f"{kb:>8}KB | {r['up_avg']*1000:>6.0f}ms {r['up_p50']*1000:>6.0f}ms {r['up_max']*1000:>6.0f}ms | "
          f"{r['dl_avg']*1000:>6.0f}ms {r['dl_p50']*1000:>6.0f}ms | {r['dl_mbps_avg']:>10.2f} {r['dl_mbps_max']:>6.2f}")

# concurrency throughput: 10 threads x 10 uploads of 512KB
import concurrent.futures
payload = os.urandom(512 * 1024)
body, ct = multipart(payload)
t0 = time.time()
n_ok = 0


def up(_):
    global n_ok
    s, b = req("POST", f"{BASE}/upload", body, {**H, "Content-Type": ct})
    if s == 200:
        with __import__("threading").Lock():
            n_ok += 1
        j = json.loads(b)
        req("DELETE", f"{BASE}/api/images/{j['id']}", None, H)


with concurrent.futures.ThreadPoolExecutor(10) as ex:
    list(ex.map(up, range(20)))
dt = time.time() - t0
print("-" * 84)
print(f"并发吞吐: {n_ok}/20 成功, {n_ok*0.5/dt:.2f} MB/s 聚合写入 ({n_ok/dt:.1f} 次/s, 总 {dt:.1f}s)")
