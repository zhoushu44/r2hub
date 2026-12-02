"""smart_test.py v2 — /smart_upload: auto mode returns two-step JSON for large, JSON for small; redirect=1 -> 307."""
import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8100"
PUB = "https://img.32dxkryyt6.de5.net"
H = {"Authorization": "Bearer zs1236547", "User-Agent": "Mozilla/5.0"}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL *** {name} {str(extra)[:200]}")


def req(method, url, data=None, headers=None, timeout=120):
    h = {"User-Agent": H["User-Agent"], **(headers or {})}
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def hdr(hd, name):
    return hd.get(name) or hd.get(name.lower())


def cleanup(j):
    if isinstance(j, dict) and j.get("id"):
        req("DELETE", f"{BASE}/api/images/{j['id']}", None, H)


print("=== 1. small file (<1MB) -> proxied JSON, one request ===")
small = os.urandom(200 * 1024)
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=small.png&content_type=image/png", small, H)
check("small -> 200 JSON (proxied)", s == 200 and b"upload_url" not in b, (s, b[:120]))
j = json.loads(b)
check("returns short_url structure", "short_url" in j and "url" in j, list(j)[:6])
cleanup(j)

print("=== 2. large file (>=1MB) -> auto mode: two-step JSON with upload_url ===")
large = os.urandom(4 * 1024 * 1024)
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=large.png&content_type=image/png", large, H)
check("large -> 200 JSON with upload_url", s == 200 and b"upload_url" in b, (s, b[:150]))
p = json.loads(b)
check("upload_url -> R2 endpoint", "r2.cloudflarestorage.com" in (p.get("upload_url") or ""), (p.get("upload_url") or "")[:80])

print("=== 3. client PUTs bytes directly to R2 (presign flow) ===")
t0 = time.time()
s, b, _ = req("PUT", p["upload_url"], large, {"Content-Type": "image/png"})
dt = time.time() - t0
check(f"direct PUT 200 ({dt:.1f}s, {4/dt:.1f} MB/s)", s == 200, (s, b[:120]))
s, b, _ = req("POST", f"{BASE}/api/presign/confirm", json.dumps({"key": p["key"], "size": len(large)}).encode(), {**H, "Content-Type": "application/json"})
check("confirm 200", s == 200, b[:60])

print("=== 4. redirect=1 -> 307 (HTTP-native optional mode) ===")
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=l4.png&content_type=image/png&redirect=1", large, H)
check("redirect=1 -> 307", s == 307, (s, b[:80]))
check("Location -> R2", "r2.cloudflarestorage.com" in (hdr(hd, "Location") or ""), (hdr(hd, "Location") or "")[:80])
check("X-R2Hub-Key present", hdr(hd, "X-R2Hub-Key") is not None, list(hd)[:9])

print("=== 5. mode=proxy forces proxy even for large ===")
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=l5.png&content_type=image/png&mode=proxy", large, H)
check("mode=proxy -> 200 JSON (proxied)", s == 200 and b"short_url" in b, s)
cleanup(json.loads(b) if s == 200 else {})

print("=== 6. verify path-3 file fetchable via custom domain, bytes identical ===")
for i in range(8):
    s, data, _ = req("GET", f"{PUB}/{p['key']}")
    if s == 200:
        break
    time.sleep(1)
check("download 200", s == 200, s)
check("SHA256 matches 4MB payload", hashlib.sha256(data).hexdigest() == hashlib.sha256(large).hexdigest(), len(data))
cleanup(p)

print(f"\n结果: 通过 {passed} / 失败 {failed}")
sys.exit(1 if failed else 0)
