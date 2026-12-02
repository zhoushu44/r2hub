"""e2e_test.py — real upload/download test through r2hub. Runs inside r2tools:py.
Usage: python /root/r2tools/e2e_test.py <bucket-label> <public-base>
"""
import hashlib
import json
import struct
import sys
import time
import urllib.request
import zlib

R2 = "http://127.0.0.1:8100"
H = {"Authorization": "Bearer zs1236547"}


def make_png(path, w=800, h=600):
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        for x in range(w):
            rows += bytes(((x * 255) // w, (y * 255) // h, ((x + y) * 255) // (w + h)))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")
    open(path, "wb").write(png)
    return png


def multipart(field, filename, content, ctype="image/png"):
    b = "----x9"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n").encode() + content + (f"\r\n--{b}--\r\n").encode()
    return body, "multipart/form-data; boundary=" + b


def req(method, url, data=None, headers=None, timeout=60):
    # Cloudflare blocks the default "Python-urllib" UA (403 error 1010). Send a browser UA.
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36", **(headers or {})}
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def main():
    label, pub = sys.argv[1], sys.argv[2]
    png = make_png("/tmp/test_real.png")
    sha0 = hashlib.sha256(png).hexdigest()
    print(f"[image] {len(png)} bytes sha256={sha0[:16]}")

    # --- 1. multipart upload via r2hub ---
    body, ct = multipart("file", "e2e.png", png)
    t0 = time.time()
    s, b, _ = req("POST", f"{R2}/upload?bucket={label}", body, {**H, "Content-Type": ct})
    up = json.loads(b)
    print(f"[1 multipart upload] http={s} {time.time()-t0:.2f}s bucket={up.get('bucket')} key={up.get('key')}")
    assert s == 200, b

    # --- 2. presign direct upload (bytes bypass r2hub) ---
    s, b, _ = req("POST", f"{R2}/api/presign", json.dumps({"filename": "e2e2.png", "size": len(png), "content_type": "image/png", "bucket": label}).encode(), {**H, "Content-Type": "application/json"})
    pre = json.loads(b)
    print(f"[2 presign] http={s} got upload_url={bool(pre.get('upload_url'))} key={pre.get('key')}")
    t0 = time.time()
    s, b, _ = req("PUT", pre["upload_url"], png, {"Content-Type": "image/png"})
    print(f"  direct PUT to R2: http={s} {time.time()-t0:.2f}s")
    s, b, _ = req("POST", f"{R2}/api/presign/confirm", json.dumps({"key": pre["key"], "size": len(png)}).encode(), {**H, "Content-Type": "application/json"})
    print(f"  confirm: http={s} {b[:40]}")

    # --- 3. download via public custom domain (CF edge); new hostnames need a few seconds for cert issuance ---
    for name, key in (("multipart", up["key"]), ("presign", pre["key"])):
        t0 = time.time()
        for attempt in range(8):
            s, data, hd = req("GET", f"{pub}/{key}")
            if s == 200:
                break
            time.sleep(3 if s in (403, 0) else 0.3)
        sha1 = hashlib.sha256(data).hexdigest()
        ok = sha1 == sha0
        print(f"[3 download {name}] http={s} bytes={len(data)} {time.time()-t0:.2f}s type={hd.get('Content-Type')} sha_match={ok}")

    # --- 4. short link 302 → final ---
    class NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    t0 = time.time()
    try:
        op = urllib.request.build_opener(NoRedir())
        resp = op.open(urllib.request.Request(f"{R2}/b/{up['key']}"), timeout=20)
        st, loc = resp.status, resp.headers.get("Location")
    except urllib.error.HTTPError as e:
        st, loc = e.code, e.headers.get("Location")
    print(f"[4 short link] http={st} -> {loc}")

    # --- 5. delete via r2hub ---
    s, b, _ = req("DELETE", f"{R2}/api/images/{up['id']}", None, H)
    print(f"[5 delete] http={s} {b[:30]}")
    s, data, _ = req("GET", f"{pub}/{up['key']}")
    print(f"  after delete: http={s} (expect 404)")
    print("DONE")


if __name__ == "__main__":
    import urllib.error
    main()
