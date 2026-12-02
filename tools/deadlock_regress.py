"""deadlock_regress.py — upload path must fail fast (not deadlock) with fake creds."""
import base64
import io
import os
import sys
import time

import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8199"
TOK = open(os.path.join(os.environ["TEMP"], "r2hub_q_tok.txt")).read().strip() if os.path.exists(os.path.join(os.environ["TEMP"], "r2hub_q_tok.txt")) else None
if not TOK:
    print("no token file; start server first")
    sys.exit(1)

H = {"Authorization": "Bearer " + TOK}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")

# multipart body
b = "----x9"
body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"t.png\"\r\nContent-Type: image/png\r\n\r\n").encode() + PNG + (f"\r\n--{b}--\r\n").encode()

t0 = time.time()
req = urllib.request.Request(f"{BASE}/upload?bucket=t1", data=body, method="POST", headers={**H, "Content-Type": f"multipart/form-data; boundary={b}"})
try:
    resp = urllib.request.urlopen(req, timeout=40)
    print(f"upload http={resp.status} {time.time()-t0:.1f}s {resp.read()[:120]}")
except urllib.error.HTTPError as e:
    print(f"upload http={e.code} {time.time()-t0:.1f}s (expected 502 with fake creds) detail={e.read()[:120]}")
except Exception as e:  # noqa: BLE001
    print(f"upload FAILED {time.time()-t0:.1f}s: {str(e)[:150]} (deadlock if ~40s)")
dt = time.time() - t0
print("VERDICT:", "OK no-deadlock" if dt < 35 else "DEADLOCK SUSPECTED")
