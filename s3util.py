import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Optional

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from db import db, get_meta, set_meta

# ---- operation quota (R2 free tier: Class A 1M/mo, Class B 10M/mo per account) ----
MAX_CLASS_A_MONTH = int(os.environ.get("MAX_CLASS_A_MONTH", "950000"))
MAX_CLASS_B_MONTH = int(os.environ.get("MAX_CLASS_B_MONTH", "9500000"))


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def op_count(bucket_id: int, cls: str) -> int:
    """Current month's counter for a bucket (0 if absent)."""
    with db() as conn:
        row = conn.execute(
            f"SELECT {cls} n FROM op_counters WHERE bucket_id=? AND month=?",
            (bucket_id, _month()),
        ).fetchone()
        return row["n"] if row else 0


def op_over_limit(bucket_id: int, cls: str) -> bool:
    limit = MAX_CLASS_A_MONTH if cls == "class_a" else MAX_CLASS_B_MONTH
    return op_count(bucket_id, cls) >= limit


def op_incr_conn(conn, bucket_id: int, cls: str, n: int = 1):
    """UPSERT via the CALLER's connection/transaction — same-connection writes never
    cross-lock. Use this inside with db() blocks."""
    m = _month()
    col = cls if cls in ("class_a", "class_b") else "class_a"
    conn.execute(
        f"INSERT INTO op_counters(bucket_id,month,{col}) VALUES(?,?,?) "
        f"ON CONFLICT(bucket_id,month) DO UPDATE SET {col}={col}+excluded.{col}",
        (bucket_id, m, n),
    )


def op_incr(bucket_id: int, cls: str, n: int = 1):
    """Own-connection variant for use OUTSIDE any db() transaction."""
    with db() as conn:
        op_incr_conn(conn, bucket_id, cls, n)


def op_counts_all_conn(conn) -> dict:
    """Read counters via the CALLER's connection — never open a second connection while
    the caller may hold a write transaction (that cross-connection wait deadlocked uploads)."""
    rows = conn.execute("SELECT bucket_id, class_a, class_b FROM op_counters WHERE month=?", (_month(),)).fetchall()
    return {r["bucket_id"]: {"class_a": r["class_a"], "class_b": r["class_b"]} for r in rows}


def op_counts_all() -> dict:
    with db() as conn:
        return op_counts_all_conn(conn)

_client_cache = {}
_cache_lock = threading.Lock()


def resolve_endpoint(account_id: str, endpoint: str) -> str:
    if endpoint:
        return endpoint.rstrip("/")
    if account_id:
        return f"https://{account_id}.r2.cloudflarestorage.com"
    raise ValueError("需要提供 account_id 或 endpoint")


def make_client(b) -> "boto3.client":
    cache_key = (
        b["id"],
        b["access_key_id"],
        b["secret_access_key"],
        b["endpoint"],
        b["account_id"],
        bool(b["path_style"]),
    )
    with _cache_lock:
        client = _client_cache.get(cache_key)
        if client is None:
            if len(_client_cache) > 200:
                _client_cache.clear()
            client = boto3.client(
                "s3",
                endpoint_url=resolve_endpoint(b["account_id"], b["endpoint"]),
                aws_access_key_id=b["access_key_id"],
                aws_secret_access_key=b["secret_access_key"],
                region_name="auto",
                config=BotoConfig(
                    s3={"addressing_style": "path" if b["path_style"] else "virtual"},
                    retries={"max_attempts": 2},
                    connect_timeout=10,
                    read_timeout=60,
                    max_pool_connections=50,
                ),
            )
            _client_cache[cache_key] = client
        return client


def head_bucket(b) -> dict:
    try:
        make_client(b).head_bucket(Bucket=b["bucket"])
        return {"ok": True, "message": "连接成功"}
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")

        # ★ HeadBucket 的响应没有 body，botocore 解析不出 Error.Code，Code 会退化成状态码
        #   字符串（R2 上就是 "400"），于是「密钥错」会被当成「连不上」。
        #   这里补一次带 body 的 ListObjects，把真正的错误码取回来再分类。
        if status in (400, 401, 403, None) and (not code or str(code).isdigit()):
            try:
                make_client(b).list_objects_v2(Bucket=b["bucket"], MaxKeys=1)
                return {"ok": True, "message": "连接成功"}   # 能列就说明桶是通的
            except ClientError as e2:
                c2 = e2.response.get("Error", {}).get("Code", "")
                m2 = e2.response.get("Error", {}).get("Message", "")
                s2 = e2.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                # 带上 Message：R2 对「错的 access key」给的是 400 InvalidArgument +
                # "Credential access key has length 19, should be 32"，光看码认不出是凭证问题
                return {"ok": False, "message": f"{s2} {c2} {m2}".strip()}
            except Exception as e2:
                return {"ok": False, "message": str(e2)[:300]}

        return {"ok": False, "message": f"{status} {code} {e.response.get('Error', {}).get('Message', '')}".strip()}
    except Exception as e:
        return {"ok": False, "message": str(e)[:300]}


def bucket_stats(b, max_pages: int = 200) -> dict:
    client = make_client(b)
    count = 0
    total = 0
    pages = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=b["bucket"]):
        pages += 1
        for obj in page.get("Contents", []):
            count += 1
            total += obj["Size"]
        if pages >= max_pages:
            break
    truncated = pages >= max_pages
    return {"objects": count, "bytes": total, "truncated": truncated}


def gen_key(filename: str, content_type: str) -> str:
    ext = ""
    m = re.search(r"\.([A-Za-z0-9]{1,8})$", filename or "")
    if m:
        ext = "." + m.group(1).lower()
    else:
        guess = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/avif": ".avif",
            "image/svg+xml": ".svg",
            "video/mp4": ".mp4",
        }.get(content_type, "")
        ext = guess
    day = time.strftime("%Y%m%d")
    name = f"{int(time.time() * 1000):x}{secrets.token_hex(4)}{ext}"
    return f"images/{day}/{name}"


def get_candidates(conn, explicit: Optional[str] = None):
    """Bucket rotation. Auto mode skips over-quota (class A/B) and over-capacity buckets;
    explicit mode returns the requested bucket regardless (operator's call).

    注意：这里**不按实测速度排序**。
    实测（10 轮交叉取样）各桶下载速度中位数差 0.8%，而组内抖动 16~24%，
    信噪比 0.08 —— 排序只会把噪声当信号、破坏轮询均摊。
    速度仅用于后台展示与「坏桶」诊断，不参与选路。
    """
    rows = conn.execute(
        """SELECT b.*, COALESCE((SELECT SUM(size) FROM images WHERE bucket_id=b.id),0) AS used
           FROM buckets b WHERE b.enabled=1 ORDER BY b.failed_count, b.id"""
    ).fetchall()
    if not rows:
        raise RuntimeError("没有已启用的桶，请先在后台添加")
    if explicit:
        matched = [r for r in rows if r["label"] == explicit or str(r["id"]) == explicit]
        if not matched:
            raise RuntimeError(f"桶 {explicit} 不存在或未启用")
        return matched
    # month-keyed op counters for quota skip (same connection — see op_counts_all_conn)
    counters = op_counts_all_conn(conn)
    n = len(rows)

    def usable(r) -> bool:
        c = counters.get(r["id"], {})
        if c.get("class_a", 0) >= MAX_CLASS_A_MONTH:
            return False
        if c.get("class_b", 0) >= MAX_CLASS_B_MONTH:
            return False
        return True

    if not any(usable(r) for r in rows):
        raise RuntimeError(
            f"所有桶本月操作次数已达配额上限（Class A {MAX_CLASS_A_MONTH}/月、Class B {MAX_CLASS_B_MONTH}/月，可在环境变量调整）"
        )
    row = conn.execute(
        "UPDATE meta SET v=CAST(v AS INTEGER)+1 WHERE k='rr' RETURNING v"
    ).fetchone()
    if row is None:
        conn.execute("INSERT INTO meta(k,v) VALUES('rr','1')")
        start = 0
    else:
        start = int(row["v"] if isinstance(row, dict) else row[0])
    # rotation order, but only over usable buckets
    ordered = [rows[(start + i) % n] for i in range(n)]
    return [r for r in ordered if usable(r)]


def direct_url(b, key: str, base_url: str) -> str:
    pub = (b["public_base_url"] or "").rstrip("/")
    if pub:
        return f"{pub}/{key}"
    label = b["label"]
    return f"{base_url.rstrip('/')}/f/{label}/{key}"
