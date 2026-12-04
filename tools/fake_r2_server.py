#!/usr/bin/env python3
"""
本地假 R2 服务器 —— 只用于端到端验证 Range/续传，不连任何云端。

把 main.make_client 换成「读本地文件」的假 S3，正确实现 Range 语义，
然后起 FastAPI。这样 /f/{label}/{key} 的全部真实逻辑（含 Range 透传、
206/416、Content-Range、Accept-Ranges）都按生产路径走。

    python tools/fake_r2_server.py            # 默认 8124 端口
"""
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.gettempdir()
OBJ = os.path.join(TMP, "fake_r2_big.png")
PORT = int(os.environ.get("FAKE_PORT", "8124"))

# 造一个可复现的 8MB 对象
if not os.path.exists(OBJ) or os.path.getsize(OBJ) != 8 * 1024 * 1024:
    with open(OBJ, "wb") as f:
        block = bytes((i * 37 + 11) % 256 for i in range(65536))   # 64KB 块
        for _ in range(128):                                       # 8MB
            f.write(block)

os.environ.setdefault("ADMIN_TOKEN", "fake-token")
os.environ["DB_PATH"] = os.path.join(TMP, "fake_r2hub.db")
os.environ["DATABASE_URL"] = ""

import main                                        # noqa: E402
from db import db                                  # noqa: E402
from botocore.exceptions import ClientError        # noqa: E402


class _Body:
    def __init__(self, b, chunk_delay=0.0):
        self._b = b
        self._d = chunk_delay

    def read(self):
        return self._b

    def iter_chunks(self, n):
        for i in range(0, len(self._b), n):
            if self._d:
                import time as _t

                _t.sleep(self._d)
            yield self._b[i : i + n]


# slow.png 用于测熔断：每 64KB 睡 60ms ≈ 1MB/s，8MB 约 8 秒
SLOW_CHUNK_DELAY = float(os.environ.get("FAKE_SLOW_DELAY", "0.06"))


class FileS3:
    """读本地文件冒充 R2，正确实现 Range"""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f:
            self.data = f.read()

    def get_object(self, Bucket, Key, Range=None):
        if Key not in ("big.png", "slow.png"):
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "no"}}, "GetObject")
        delay = SLOW_CHUNK_DELAY if Key == "slow.png" else 0.0
        body = self.data
        resp = {
            "Body": _Body(body, delay),
            "ContentLength": len(body),
            "ContentType": "image/png",
            "ETag": '"fakeetag"',
        }
        if Range:
            m = re.match(r"bytes=(\d*)-(\d*)$", Range.strip())
            if not m:
                raise ClientError({"Error": {"Code": "InvalidRange"}}, "GetObject")
            s, e = m.group(1), m.group(2)
            if s == "":
                n = int(e or 0)
                start, end = max(len(body) - n, 0), len(body) - 1
            else:
                start = int(s)
                end = int(e) if e else len(body) - 1
                if start >= len(body):
                    raise ClientError({"Error": {"Code": "InvalidRange"}}, "GetObject")
                end = min(end, len(body) - 1)
            chunk = body[start : end + 1]
            resp.update(Body=_Body(chunk, delay), ContentLength=len(chunk),
                        ContentRange=f"bytes {start}-{end}/{len(body)}")
        return resp


def seed():
    with db() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO buckets
               (label, account_id, access_key_id, secret_access_key, bucket,
                endpoint, public_base_url, path_style, enabled)
               VALUES ('test','acc','AK','SK','fake-bucket','','',1,1)"""
        )
        row = conn.execute("SELECT id FROM buckets WHERE label='test'").fetchone()
        conn.execute("DELETE FROM images WHERE key IN ('big.png','slow.png')")
        for k in ("big.png", "slow.png"):
            conn.execute(
                "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES (?,?,?,?,?)",
                (row["id"], k, k, os.path.getsize(OBJ), "image/png"),
            )


seed()
main.make_client = lambda row: FileS3(OBJ)      # ★ 唯一改动：S3 换成读本地文件

if __name__ == "__main__":
    import uvicorn

    print(f"fake R2 ready on http://127.0.0.1:{PORT}/f/test/big.png "
          f"({os.path.getsize(OBJ)} bytes)", flush=True)
    uvicorn.run(main.app, host="127.0.0.1", port=PORT, log_level="warning")
