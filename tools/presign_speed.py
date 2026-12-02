"""presign_speed.py — compare 8MB upload: via-r2hub proxy vs presign direct PUT to R2."""
import hashlib
import json
import os
import statistics
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8100"
H = {"Authorization": "Bearer zs1236547"}
UA = {"User-Agent": "Mozilla/5.0 Chrome/131.0"}


def req(method, url, data=None, headers=None, timeout=180):
    h = {"User-Agent": UA["User-Agent"], **(headers or {})}
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


SIZE = 8 * 1024 * 1024
payload = os.urandom(SIZE)

# A: presign direct PUT (bytes bypass server)
t_presign, t_put = [], []
for _ in range(3):
    t0 = time.time()
    s, b = req("POST", f"{BASE}/api/presign", json.dumps({"filename": "sp8.png", "size": SIZE, "content_type": "application/octet-stream"}).encode(), {**H, "Content-Type": "application/json"})
    p = json.loads(b)
    t_presign.append(time.time() - t0)
    t0 = time.time()
    s, _ = req("PUT", p["upload_url"], payload, {"Content-Type": "application/octet-stream"})
    t_put.append(time.time() - t0)
    req("POST", f"{BASE}/api/presign/confirm", json.dumps({"key": p["key"], "size": SIZE}).encode(), {**H, "Content-Type": "application/json"})
    req("DELETE", f"{BASE}/api/images/{p['id']}", None, H)

print(f"8MB 预签名直传 (n=3):")
print(f"  presign 请求:  avg {statistics.mean(t_presign)*1000:.0f}ms")
print(f"  PUT 到 R2:     avg {statistics.mean(t_put):.2f}s  p50 {statistics.median(t_put):.2f}s  -> {SIZE/1024/1024/statistics.mean(t_put):.2f} MB/s")
