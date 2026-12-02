"""smart_test.py — verify /smart_upload both paths (proxy for small, 307->R2 for large)."""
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


def req(method, url, data=None, headers=None, timeout=120, redirects=True):
    r = urllib.request.Request(url, data=data, method=method, headers=headers)
    if redirects:
        try:
            resp = urllib.request.urlopen(r, timeout=timeout)
            return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


class NoRedir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


print("=== 1. small file -> proxied (direct JSON response) ===")
small = os.urandom(200 * 1024)
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=small.png&content_type=image/png", small, H, redirects=False)
check("small -> 200 JSON (no redirect)", s == 200 and b"upload_url" not in b, (s, b[:120]))
j = json.loads(b)
check("returns short_url structure", "short_url" in j and "url" in j and j["bucket"], list(j)[:6])

print("=== 2. large file -> 307 to presigned R2 ===")
large = os.urandom(4 * 1024 * 1024)
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=large.png&content_type=image/png", large, H, redirects=False)
check("large -> 307", s == 307, (s, b[:120]))
loc = hd.get("Location")
check("Location -> R2 endpoint", loc and "r2.cloudflarestorage.com" in loc, (loc or "")[:80])
check("X-R2Hub-Key header", "X-R2Hub-Key" in hd, list(hd)[:8])

print("=== 3. follow redirect with default client (bytes re-PUT) ===")
t0 = time.time()
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=large2.png&content_type=image/png", large, H, redirects=True)
dt = time.time() - t0
check(f"follow 307 end-to-end 200 ({dt:.1f}s)", s == 200, (s, b[:150]))
j = json.loads(b) if s == 200 and b.startswith(b"{") else {}
check("final JSON has short_url", "short_url" in j, list(j)[:6])

print("=== 4. mode=proxy forces proxy path even for large ===")
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=l3.png&content_type=image/png&mode=proxy", large, H, redirects=False)
check("mode=proxy -> 200 JSON", s == 200 and b"short_url" in b, s)
if s == 200:
    j = json.loads(b)
    req("DELETE", f"{BASE}/api/images/{j['id']}", None, H)

print("=== 5. mode=direct forces redirect even for small ===")
s, b, hd = req("POST", f"{BASE}/smart_upload?filename=s2.png&content_type=image/png&mode=direct", PNG, H, redirects=False)
check("mode=direct -> 307", s == 307, s)

print("=== 6. verify large file from path 3 is fetchable & correct ===")
if j.get("key"):
    for i in range(8):
        s, data, _ = req("GET", f"{PUB}/{j['key']}")
        if s == 200:
            break
        time.sleep(1)
    check("download 200", s == 200, s)
    check("SHA256 matches 4MB payload", hashlib.sha256(data).hexdigest() == hashlib.sha256(large).hexdigest(), len(data))
    req("DELETE", f"{BASE}/api/images/{j['id']}", None, H)

print(f"\n结果: 通过 {passed} / 失败 {failed}")
sys.exit(1 if failed else 0)
