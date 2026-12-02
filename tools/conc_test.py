"""conc_test.py — concurrent upload/download stress test through r2hub. Runs inside r2tools:py (network host).
Usage: python conc_test.py <bucket-label> <public-base> <threads> <uploads> [size_kb]
Each upload: random PNG-like bytes (size_kb), multipart via r2hub, then download via public base and verify sha256.
"""
import concurrent.futures
import hashlib
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request

R2 = "http://127.0.0.1:8100"
H = {"Authorization": "Bearer zs1236547"}
label, pub = sys.argv[1], sys.argv[2]
THREADS = int(sys.argv[3])
N = int(sys.argv[4])
SIZE_KB = int(sys.argv[5]) if len(sys.argv) > 5 else 64

lock = threading.Lock()
stats = {"up_ok": 0, "up_fail": 0, "dl_ok": 0, "dl_fail": 0, "sha_bad": 0, "up_t": [], "dl_t": [], "errors": []}
bucket_dist = {}


def multipart(field, filename, content, ctype="image/png"):
    b = "----x9" + os.urandom(4).hex()
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n").encode() + content + (f"\r\n--{b}--\r\n").encode()
    return body, "multipart/form-data; boundary=" + b


def req(method, url, data=None, headers=None, timeout=60):
    # Cloudflare blocks the default "Python-urllib" UA with 403 error 1010 (bot signature). Send a browser UA.
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36", **(headers or {})}
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # noqa: BLE001
        return 0, str(e).encode()


def one(i):
    payload = os.urandom(SIZE_KB * 1024)
    sha = hashlib.sha256(payload).hexdigest()
    body, ct = multipart("file", f"c{i}.png", payload)
    t0 = time.time()
    s, b = req("POST", f"{R2}/upload?bucket={label}", body, {**H, "Content-Type": ct})
    t_up = time.time() - t0
    with lock:
        if s == 200:
            stats["up_ok"] += 1
            stats["up_t"].append(t_up)
            j = json.loads(b)
            bucket_dist[j.get("bucket")] = bucket_dist.get(j.get("bucket"), 0) + 1
        else:
            stats["up_fail"] += 1
            stats["errors"].append(f"up {s}: {b[:80]}")
            return
    # retry GET a few times (R2 eventual consistency right after PUT)
    t0 = time.time()
    for attempt in range(4):
        s, data = req("GET", f"{pub}/{j['key']}")
        if s == 200:
            break
        time.sleep(0.25 * (attempt + 1))
    t_dl = time.time() - t0
    with lock:
        if s == 200 and hashlib.sha256(data).hexdigest() == sha:
            stats["dl_ok"] += 1
            stats["dl_t"].append(t_dl)
        elif s == 200:
            stats["sha_bad"] += 1
        else:
            stats["dl_fail"] += 1
            stats["errors"].append(f"dl {s}: {data[:60]}")
    req("DELETE", f"{R2}/api/images/{j['id']}", None, H)


t0 = time.time()
with concurrent.futures.ThreadPoolExecutor(THREADS) as ex:
    list(ex.map(one, range(N)))
total = time.time() - t0

up_t, dl_t = stats["up_t"], stats["dl_t"]
print(f"threads={THREADS} uploads={N} size={SIZE_KB}KB total={total:.1f}s")
print(f"upload: ok={stats['up_ok']} fail={stats['up_fail']}  avg={sum(up_t)/len(up_t)*1000 if up_t else 0:.0f}ms  p50={sorted(up_t)[len(up_t)//2]*1000 if up_t else 0:.0f}ms  max={max(up_t)*1000 if up_t else 0:.0f}ms")
print(f"download: ok={stats['dl_ok']} fail={stats['dl_fail']} sha_bad={stats['sha_bad']}  avg={sum(dl_t)/len(dl_t)*1000 if dl_t else 0:.0f}ms  p50={sorted(dl_t)[len(dl_t)//2]*1000 if dl_t else 0:.0f}ms  max={max(dl_t)*1000 if dl_t else 0:.0f}ms")
print(f"throughput: {stats['up_ok']/total:.1f} uploads/s, {stats['up_ok']*SIZE_KB/1024/total:.2f} MB/s")
print(f"bucket distribution: {bucket_dist}")
if stats["errors"]:
    print("first errors:", *stats["errors"][:5], sep="\n  ")
