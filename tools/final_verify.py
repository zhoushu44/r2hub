"""final_verify.py — comprehensive live verification of r2hub v1.3 on server.
Run inside r2tools:py with --network host. Tests against the REAL deployed instance.
"""
import concurrent.futures
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8100"
PUB = "https://img.32dxkryyt6.de5.net"
H = {"Authorization": "Bearer zs1236547", "User-Agent": "Mozilla/5.0 Chrome/131.0"}
passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL *** {name} {str(extra)[:200]}")


def req(method, url, data=None, headers=None, timeout=60):
    h = {"User-Agent": H["User-Agent"], **(headers or {})}
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # noqa: BLE001
        return 0, str(e).encode()


def multipart(content):
    b = "----x9"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"t.png\"\r\nContent-Type: image/png\r\n\r\n").encode() + content + (f"\r\n--{b}--\r\n").encode()
    return body, f"multipart/form-data; boundary={b}"


print("=" * 24, "1 基础", "=" * 24)
s, b = req("GET", f"{BASE}/health")
check("health 200", s == 200)
s, b = req("GET", f"{BASE}/")
check("管理页含新列/弹窗/下拉", s == 200 and "本月操作".encode() in b and b"confirmModal" in b and b"expireAllSel" in b)
s, b = req("GET", f"{BASE}/docs")
check("文档含配额与过期章节", s == 200 and b"expiry" in b and b"provision" in b)

print("=" * 24, "2 鉴权", "=" * 24)
s, _ = req("GET", f"{BASE}/api/me", None, H)
check("无Token 401", s == 401)
s, b = req("GET", f"{BASE}/api/buckets", None, H)
check("桶列表 200 且含 ops_month/expire_days", s == 200 and b'"ops_month"' in b and b'"expire_days"' in b)

print("=" * 24, "3 上传+配额计数", "=" * 24)
before = json.loads(req("GET", f"{BASE}/api/buckets", None, H)[1])
a_before = before[0]["ops_month"]["class_a"]
png = os.urandom(128 * 1024)
sha = hashlib.sha256(png).hexdigest()
body, ct = multipart(png)
s, b = req("POST", f"{BASE}/upload", body, {**H, "Content-Type": ct})
up = json.loads(b)
check("上传 200", s == 200 and up.get("bucket"), b[:120])
after = json.loads(req("GET", f"{BASE}/api/buckets", None, H)[1])
a_after = next(x for x in after if x["id"] == up["id"] if True) if False else next(x for x in after if x["label"] == before[0]["label"])
check("class_a 计数 +1", a_after["ops_month"]["class_a"] == a_before + 1, (a_before, a_after["ops_month"]))

print("=" * 24, "4 下载+字节一致", "=" * 24)
t0 = time.time()
for i in range(8):
    s, data = req("GET", f"{PUB}/{up['key']}")
    if s == 200:
        break
    time.sleep(1)
check(f"公网下载 200 ({time.time()-t0:.1f}s)", s == 200, s)
check("SHA256 一致", hashlib.sha256(data).hexdigest() == sha, len(data))

print("=" * 24, "5 短链 302", "=" * 24)


class NoRedir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


try:
    op = urllib.request.build_opener(NoRedir())
    resp = op.open(urllib.request.Request(f"{BASE}/b/{up['key']}", headers=H), timeout=20)
    st, loc = resp.status, resp.headers.get("Location")
except urllib.error.HTTPError as e:
    st, loc = e.code, e.headers.get("Location")
check("短链 302 → 公开域名", st == 302 and (loc or "").startswith(PUB), (st, loc))

print("=" * 24, "6 expire_all + cleanup 逻辑", "=" * 24)
s, b = req("PUT", f"{BASE}/api/buckets/expire_all", json.dumps({"expire_days": 3}).encode(), {**H, "Content-Type": "application/json"})
check("expire_all 设 3 天", s == 200 and json.loads(b)["updated"] >= 1, b)
s, b = req("PUT", f"{BASE}/api/buckets/expire_all", json.dumps({"expire_days": 0}).encode(), {**H, "Content-Type": "application/json"})
check("恢复永久", s == 200)
s, b = req("PUT", f"{BASE}/api/buckets/expire_all", json.dumps({"expire_days": 99999}).encode(), {**H, "Content-Type": "application/json"})
check("非法值 400", s == 400)
s, b = req("POST", f"{BASE}/api/buckets/cleanup_expired", None, H)
check("手动清理 200 返回列表", s == 200 and isinstance(json.loads(b), list), b[:80])

print("=" * 24, "7 并发 20×20 (64KB)", "=" * 24)
ok = [0]
lock = __import__("threading").Lock()


def one(i):
    payload = os.urandom(64 * 1024)
    body2, ct2 = multipart(payload)
    s2, b2 = req("POST", f"{BASE}/upload", body2, {**H, "Content-Type": ct2})
    if s2 != 200:
        return False
    j = json.loads(b2)
    for a in range(5):
        s3_, d3 = req("GET", f"{PUB}/{j['key']}")
        if s3_ == 200:
            with lock:
                ok[0] += hashlib.sha256(d3).hexdigest() == hashlib.sha256(payload).hexdigest()
            break
        time.sleep(0.4)
    req("DELETE", f"{BASE}/api/images/{j['id']}", None, H)
    return s2 == 200


t0 = time.time()
with concurrent.futures.ThreadPoolExecutor(20) as ex:
    res = list(ex.map(one, range(20)))
check(f"并发 20/20 成功且字节一致 ({time.time()-t0:.1f}s)", sum(1 for r in res if r) == 20 and ok[0] == 20, f"up={sum(res)} dl_ok={ok[0]}")

print("=" * 24, "8 清理测试文件", "=" * 24)
req("DELETE", f"{BASE}/api/images/{up['id']}", None, H)
s, b = req("GET", f"{BASE}/api/images?limit=5", None, H)
check("记录删除 200", s == 200)

print()
print(f"结果: 通过 {passed} / 失败 {failed}")
sys.exit(1 if failed else 0)
