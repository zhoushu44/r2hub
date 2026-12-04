import asyncio
import hashlib
import hmac
import logging
import mimetypes
import os
import secrets
from typing import Optional
from urllib.parse import urlsplit, quote

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.security.utils import get_authorization_scheme_param
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from botocore.exceptions import ClientError

from db import db, init_db, insert_returning_id
from s3util import bucket_stats, direct_url, gen_key, get_candidates, head_bucket, make_client, op_counts_all, op_incr, op_incr_conn

ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
if not ADMIN_TOKEN:
    raise SystemExit("环境变量 ADMIN_TOKEN 未设置")
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "50"))
MAX_BUCKET_GB = float(os.environ.get("MAX_BUCKET_GB", "9.5"))
UNHEALTHY_FAILS = int(os.environ.get("UNHEALTHY_FAILS", "5"))
CHECK_INTERVAL_MIN = int(os.environ.get("CHECK_INTERVAL_MIN", "1440"))  # default daily: HeadBucket costs Class B quota
APP_VERSION = os.environ.get("APP_VERSION", "1.3")
LINK_MODE = os.environ.get("LINK_MODE", "redirect").lower()
THREADPOOL_TOKENS = int(os.environ.get("THREADPOOL_TOKENS", "100"))
# Public entry used when building short_url/proxied_url. When set (e.g. behind nginx),
# overrides the Host the request arrived with, so returned links work from anywhere.
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").strip().rstrip("/")

# 图片内容不可变（key 随机唯一），可以放心让边缘缓存一年。
# 不写这个头的话 R2 回默认 max-age=14400(4h)，过期就回源，跨境场景每次都会慢一遍。
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
# 健康检查里的测速探针：只读对象头部 256KB，几乎不耗流量/配额
SPEED_PROBE_BYTES = int(os.environ.get("SPEED_PROBE_BYTES", str(256 * 1024)))
SPEED_PROBE_TRIES = int(os.environ.get("SPEED_PROBE_TRIES", "5"))
# 探针读回来的字节数少于此值时不算速度：小对象的耗时几乎全是延迟，算出来没有意义
MIN_PROBE_BODY = int(os.environ.get("MIN_PROBE_BODY", "65536"))
SPEED_MIN_KBPS = float(os.environ.get("SPEED_MIN_KBPS", "100"))

# 桶健康分级：只用于「把真正坏掉的桶显示出来」，不参与选路。
# 排序：越靠前越严重，前端按这个顺序优先展示。
HEALTH_LEVELS = [
    ("auth", "鉴权失败", "err"),
    ("unreachable", "连不上", "err"),
    ("probe_failed", "能连不能下", "err"),
    ("slow", "偏慢", "warn"),
    ("degraded", "有失败记录", "warn"),
    ("unknown", "未检查", "muted"),
    ("disabled", "已停用", "muted"),
    ("ok", "正常", "okc"),
]
HEALTH_LABEL = {k: (label, cls) for k, label, cls in HEALTH_LEVELS}
HEALTH_SEVERITY = {k: i for i, (k, _, _) in enumerate(HEALTH_LEVELS)}
# 这些是「事故级」结论：即便桶已被自动停用，也要继续标红并计入故障
FAULT_LEVELS = ("auth", "unreachable", "probe_failed")

app = FastAPI(title="R2 Hub", docs_url=None, redoc_url=None)
log = logging.getLogger("uvicorn.error")
init_db()


def auth(request: Request):
    auth_header = request.headers.get("Authorization", "")
    scheme, param = get_authorization_scheme_param(auth_header)
    if scheme.lower() != "bearer" or not hmac.compare_digest(param, ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="未授权")


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _touch_api_key(key_id: int):
    from datetime import datetime

    try:
        with db() as conn:
            conn.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), key_id))
    except Exception:
        pass


def auth_upload(request: Request):
    auth_header = request.headers.get("Authorization", "")
    scheme, param = get_authorization_scheme_param(auth_header)
    if scheme.lower() != "bearer" or not param:
        raise HTTPException(status_code=401, detail="未授权")
    if hmac.compare_digest(param, ADMIN_TOKEN):
        return
    kh = _sha(param)
    with db() as conn:
        row = conn.execute("SELECT id FROM api_keys WHERE key_hash=? AND enabled=1", (kh,)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="未授权")
    _touch_api_key(row["id"])


class BucketIn(BaseModel):
    label: str
    account_id: str = ""
    access_key_id: str = ""
    secret_access_key: str = ""
    bucket: str
    endpoint: str = ""
    public_base_url: str = ""
    path_style: bool = True
    enabled: bool = True
    check_interval_min: int = 0  # 0 = follow global CHECK_INTERVAL_MIN
    expire_days: int = 0  # 0 = keep forever; N = auto-delete images older than N days


class BulkIn(BaseModel):
    buckets: list[BucketIn]


class ProvisionIn(BaseModel):
    """One account to auto-provision with a Global API Key (+ optional DNSHE for the domain)."""
    label: str
    cf_email: str
    cf_global_key: str
    bucket: str = ""
    zone_name: str = ""
    account_id: str = ""
    dnshe_api_key: str = ""
    dnshe_api_secret: str = ""
    dnshe_credential_name: str = ""  # use a saved DNSHE credential by name
    root_domain: str = "de5.net"
    zone_name: str = ""
    public_host: str = ""  # custom hostname; default img.{zone}, falls back to {label}.{zone}
    wait_zone: bool = True


class CloudflareAccountIn(BaseModel):
    account_id: str
    email: Optional[str] = None
    global_key: Optional[str] = None
    api_token: Optional[str] = None


class DNSHEAccountIn(BaseModel):
    name: str
    api_key: Optional[str] = None
    api_secret: Optional[str] = None


class ApiKeyIn(BaseModel):
    name: str
    enabled: Optional[bool] = None


@app.get("/api/keys")
def list_keys(_=Depends(auth)):
    with db() as conn:
        rows = conn.execute("SELECT * FROM api_keys ORDER BY id DESC").fetchall()
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "key_prefix": r["key_prefix"],
            "enabled": bool(r["enabled"]),
            "created_at": r["created_at"],
            "last_used_at": r["last_used_at"] or "-",
        }
        for r in rows
    ]


@app.post("/api/keys")
def create_key(k: ApiKeyIn, _=Depends(auth)):
    name = k.name.strip() or "default"
    raw = "r2h_" + secrets.token_hex(16)
    with db() as conn:
        conn.execute(
            "INSERT INTO api_keys(name,key_prefix,key_hash) VALUES(?,?,?)",
            (name, raw[:10] + "...", _sha(raw)),
        )
    return {"key": raw, "name": name}


@app.put("/api/keys/{kid}")
def update_key(kid: int, k: ApiKeyIn, _=Depends(auth)):
    if k.enabled is None:
        raise HTTPException(400, "需要 enabled 字段")
    with db() as conn:
        row = conn.execute("SELECT id FROM api_keys WHERE id=?", (kid,)).fetchone()
        if not row:
            raise HTTPException(404, "密钥不存在")
        conn.execute("UPDATE api_keys SET enabled=? WHERE id=?", (1 if k.enabled else 0, kid))
    return {"ok": True}


@app.delete("/api/keys/{kid}")
def delete_key(kid: int, _=Depends(auth)):
    with db() as conn:
        row = conn.execute("SELECT id FROM api_keys WHERE id=?", (kid,)).fetchone()
        if not row:
            raise HTTPException(404, "密钥不存在")
        conn.execute("DELETE FROM api_keys WHERE id=?", (kid,))
    return {"ok": True}


@app.get("/health")
def health():
    # 带上版本与能力标记，方便升级后一眼确认新版本是否真的跑起来了
    return {
        "status": "ok",
        "version": APP_VERSION,
        "features": ["range", "health_grade", "immutable_cache"],
    }


@app.get("/api/me")
def me(_=Depends(auth)):
    return {"ok": True}


# 判定「是凭证问题」而不是「网络连不上」的标记。
# R2 上错误密钥的两种真实表现：
#   真 key + 错 secret → 403 SignatureDoesNotMatch
#   错的/残缺 access key → 400 InvalidArgument + "Credential access key has length 19, should be 32"
# 后者虽然不是 403，但显然是凭证问题，所以把 message 里的关键词也纳入判定。
AUTH_ERROR_MARKS = (
    "401", "403",
    "signaturedoesnotmatch", "invalidaccesskeyid", "accessdenied", "invalidtoken",
    "credential", "unauthorized", "not authorized",
)


def _is_auth_error(message: str) -> bool:
    low = message.lower()
    return any(m in low for m in AUTH_ERROR_MARKS)


def _persist_test(conn, bid: int, result: dict):
    from datetime import datetime

    conn.execute(
        "UPDATE buckets SET last_checked=?, last_status=?, last_speed_kbps=?, last_ttfb_ms=?,"
        " last_health=? WHERE id=?",
        (
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            result["message"],
            float(result.get("speed_kbps") or 0),
            int(result.get("ttfb_ms") or 0),
            result.get("health") or "",
            bid,
        ),
    )


def _classify_health(enabled, failed_count: int, last_checked: str, last_status: str,
                     speed_kbps: float, stored: str = "") -> str:
    """把桶的原始状态归成一个可展示的结论。

    优先级：故障(即使已自动停用) > 手动停用 > 其余巡检结论。
    优先用巡检写入的结论；老数据（没写过的）用字段兜底推断，保证历史桶也能显示。

    ★ 「自动停用」和「手动停用」必须分开：
      鉴权失败/连不上会被巡检自动停用（`enabled=0`），但那是事故，
      要标红并进故障横幅，不能因为停用就变成灰色的「已停用」——那样会被
      当成人为操作而被忽略。手动停用（用户自己关的）才显示灰色。
      用户手动停用时 update_bucket 会清掉 last_health，所以这里靠 stored 区分。
    """
    if not enabled:
        # 只认巡检写下来的结论（stored）：用户手动停用时 update_bucket 会把它清空，
        # 于是落成灰色「已停用」；自动停用则保留故障结论，继续标红。
        return stored if stored in FAULT_LEVELS else "disabled"
    if stored in HEALTH_LABEL:
        return stored
    if not (last_checked or "").strip():
        return "unknown"
    if _is_auth_error(last_status or ""):
        return "auth"
    if failed_count and failed_count > 0:
        return "degraded"
    if speed_kbps and speed_kbps > 0:
        return "slow" if speed_kbps < SPEED_MIN_KBPS else "ok"
    return "ok"


def speed_probe(row) -> dict:
    """用桶内真实对象做 SPEED_PROBE_BYTES 的 Range 读，量真实下载速度。

    只测一次小分片，几乎不耗流量（256KB），正常情况代价 = 1 次 Class B。

    ★ 为什么要试多个 key：平台记录和 R2 对象可能不同步（预签名上传失败、
      外部删对象、过期清理只删了一边），最新那条记录未必真存在。
      所以最多试 SPEED_PROBE_TRIES 条，全 404 再退回 list_objects_v2 兜底，
      避免把「记录失效」误判成「桶坏了」。
    返回 {"kbps": float, "ttfb_ms": int, "message": str}
    """
    import time as _t

    with db() as conn:
        rows = conn.execute(
            "SELECT key FROM images WHERE bucket_id=? ORDER BY id DESC LIMIT ?",
            (row["id"], SPEED_PROBE_TRIES),
        ).fetchall()

    try:
        cl = make_client(row)
    except Exception as e:
        return {"kbps": 0.0, "ttfb_ms": 0, "message": f"测速失败: {str(e)[:100]}"}

    rng = f"bytes=0-{SPEED_PROBE_BYTES - 1}"
    obj, t0, skipped = None, None, 0

    for r in rows:
        t = _t.time()
        try:
            obj = cl.get_object(Bucket=row["bucket"], Key=r["key"], Range=rng)
            t0 = t
            break
        except ClientError as e:
            code = str((e.response or {}).get("Error", {}).get("Code", ""))
            if code in ("NoSuchKey", "NotFound", "404"):
                skipped += 1
                continue
            return {"kbps": 0.0, "ttfb_ms": 0, "message": f"测速失败: {str(e)[:100]}"}
        except Exception as e:
            return {"kbps": 0.0, "ttfb_ms": 0, "message": f"测速失败: {str(e)[:100]}"}

    if obj is None:
        # 兜底：从 R2 直接列一个真实对象（ListObjects 是 Class A，只在记录失效时才用）
        # 取「最大的那个」而不是字典序第一——小对象（几十字节）的耗时全是延迟，
        # 拿来算吞吐会得出 0.1KB/s 这种毫无意义的数字，进而误判成慢桶。
        try:
            lst = cl.list_objects_v2(Bucket=row["bucket"], MaxKeys=1000)
            contents = lst.get("Contents") or []
        except Exception as e:
            if not rows:
                return {"kbps": 0.0, "ttfb_ms": 0, "message": "无对象可测"}
            return {"kbps": 0.0, "ttfb_ms": 0, "message": f"测速失败: {str(e)[:100]}"}
        if not contents:
            return {"kbps": 0.0, "ttfb_ms": 0, "message": "无对象可测"}
        k = max(contents, key=lambda o: o.get("Size") or 0)["Key"]
        t0 = _t.time()
        try:
            obj = cl.get_object(Bucket=row["bucket"], Key=k, Range=rng)
        except Exception as e:
            return {"kbps": 0.0, "ttfb_ms": 0, "message": f"测速失败: {str(e)[:100]}"}

    ttfb_ms = int((_t.time() - t0) * 1000)
    body = obj["Body"].read()
    el = max(_t.time() - t0, 1e-6)
    kbps = len(body) / 1024.0 / el
    note = f" · 跳过{skipped}个失效记录" if skipped else ""

    # 桶里只有几十字节的小图时，吞吐测不出来（耗时全是延迟），不能据此判慢
    if len(body) < MIN_PROBE_BODY:
        return {
            "kbps": 0.0,
            "ttfb_ms": ttfb_ms,
            "insufficient": True,
            "message": f"对象过小({len(body)}B)不足以测速 · 首字节{ttfb_ms}ms{note}",
        }

    slow = kbps < SPEED_MIN_KBPS
    return {
        "kbps": round(kbps, 1),
        "ttfb_ms": ttfb_ms,
        "insufficient": False,
        "message": f"{kbps:.0f}KB/s · 首字节{ttfb_ms}ms"
        + (f" ⚠️慢(<{SPEED_MIN_KBPS:.0f})" if slow else "")
        + note,
    }


def _check_all_sync(only_due: bool = False) -> list:
    """Check all enabled buckets. only_due=True respects per-bucket check_interval_min."""
    from datetime import datetime, timedelta

    report = []
    now = datetime.now()
    with db() as conn:
        rows = conn.execute("SELECT * FROM buckets WHERE enabled=1").fetchall()
    for row in rows:
        if only_due:
            iv = int(row["check_interval_min"] or 0) or CHECK_INTERVAL_MIN
            if iv <= 0:
                continue
            last = row["last_checked"]
            if last:
                try:
                    if now - datetime.strptime(last, "%Y-%m-%d %H:%M:%S") < timedelta(minutes=iv):
                        continue
                except ValueError:
                    pass
        result = head_bucket(row)
        op_incr(row["id"], "class_b")  # HeadBucket = Class B
        if result["ok"]:
            # 连得上不代表下得动：加一步低流量测速探针
            probe = speed_probe(row)
            result["speed_kbps"] = probe["kbps"]
            result["ttfb_ms"] = probe["ttfb_ms"]
            result["message"] = f'{result["message"]} | {probe["message"]}'
            if probe.get("insufficient"):
                # 桶里只有小图，测不出速度 —— 无法判定，不误报成故障
                result["health"] = "ok"
            elif probe["kbps"] <= 0 and "失败" in probe["message"]:
                result["health"] = "probe_failed"
            elif probe["kbps"] < SPEED_MIN_KBPS:
                result["health"] = "slow"
            else:
                result["health"] = "ok"
        else:
            result["health"] = "auth" if _is_auth_error(result["message"]) else "unreachable"
        with db() as conn:
            _persist_test(conn, row["id"], result)
            if not result["ok"]:
                if _is_auth_error(result["message"]) or row["failed_count"] + 1 >= UNHEALTHY_FAILS:
                    conn.execute("UPDATE buckets SET enabled=0 WHERE id=?", (row["id"],))
                    result["disabled"] = True
                else:
                    conn.execute("UPDATE buckets SET failed_count=failed_count+1 WHERE id=?", (row["id"],))
            else:
                conn.execute("UPDATE buckets SET failed_count=0 WHERE id=?", (row["id"],))
        report.append({"label": row["label"], "id": row["id"], **result})
    return report


async def _check_all_async(only_due: bool = False):
    return await asyncio.to_thread(_check_all_sync, only_due)


@app.post("/api/buckets/check_all")
async def check_all(_=Depends(auth)):
    return await _check_all_async()


class ExpireAllIn(BaseModel):
    expire_days: int  # 0 = 永久


@app.put("/api/buckets/expire_all")
def expire_all(p: ExpireAllIn, _=Depends(auth)):
    """一键把所有桶的过期天数设为同一个值（桶列表头部的下拉）。"""
    if p.expire_days < 0 or p.expire_days > 3650:
        raise HTTPException(400, "expire_days 取值 0（永久）~ 3650")
    with db() as conn:
        n = conn.execute("SELECT COUNT(*) n FROM buckets").fetchone()["n"]
        conn.execute("UPDATE buckets SET expire_days=?", (p.expire_days,))
    return {"ok": True, "updated": n, "expire_days": p.expire_days}


def _cleanup_expired_sync() -> list:
    """Delete expired images (per-bucket expire_days) from R2 and the DB. Returns report rows."""
    from datetime import datetime, timedelta

    report = []
    now = datetime.now()
    with db() as conn:
        buckets = {b["id"]: b for b in conn.execute("SELECT * FROM buckets").fetchall()}
        expired = conn.execute("SELECT * FROM images").fetchall()
    deleted = 0
    errors = []
    for img in expired:
        b = buckets.get(img["bucket_id"])
        if not b:
            continue
        days = int(b["expire_days"] or 0)
        if days <= 0:
            continue
        try:
            created = datetime.strptime(img["created_at"], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if now - created < timedelta(days=days):
            continue
        try:
            make_client(b).delete_object(Bucket=b["bucket"], Key=img["key"])
        except Exception as e:  # noqa: BLE001
            errors.append(f"{img['key']}: {str(e)[:120]}")
            continue
        with db() as conn:
            conn.execute("DELETE FROM images WHERE id=?", (img["id"],))
        deleted += 1
        report.append({"bucket": b["label"], "key": img["key"], "age_days": (now - created).days})
    if errors:
        log.warning(f"[cleanup] {len(errors)} delete errors: {errors[:3]}")
    log.info(f"[cleanup] deleted {deleted} expired images")
    return report


async def _cleanup_expired_async():
    return await asyncio.to_thread(_cleanup_expired_sync)


@app.post("/api/buckets/cleanup_expired")
async def cleanup_expired(_=Depends(auth)):
    """手动触发一次过期清理（也每小时自动跑）。"""
    return await _cleanup_expired_async()


@app.on_event("startup")
async def tune_threadpool():
    try:
        from anyio.to_thread import current_default_thread_limiter

        current_default_thread_limiter().total_tokens = THREADPOOL_TOKENS
    except Exception:
        pass


@app.on_event("startup")
async def scheduled_health_check():
    if CHECK_INTERVAL_MIN <= 0:
        return

    async def runner():
        # tick every minute; each bucket is checked when its own interval has elapsed
        while True:
            await asyncio.sleep(60)
            try:
                await _check_all_async(only_due=True)
            except Exception:
                pass

    asyncio.create_task(runner())


@app.on_event("startup")
async def scheduled_expiry_cleanup():
    async def runner():
        # hourly sweep; per-bucket expire_days decides what actually gets deleted
        while True:
            try:
                await _cleanup_expired_async()
            except Exception:
                pass
            await asyncio.sleep(3600)

    asyncio.create_task(runner())


@app.get("/api/buckets")
def list_buckets(_=Depends(auth)):
    ops = op_counts_all()
    with db() as conn:
        rows = conn.execute(
            """SELECT b.*, COALESCE((SELECT SUM(size) FROM images WHERE bucket_id=b.id),0) AS used
               FROM buckets b ORDER BY b.id"""
        ).fetchall()
        counts = {
            r["bucket_id"]: {"count": r["n"]}
            for r in conn.execute(
                "SELECT bucket_id, COUNT(*) n FROM images GROUP BY bucket_id"
            ).fetchall()
        }
    out = []
    for r in rows:
        enabled = bool(r["enabled"])
        stored = r["last_health"] or ""
        health = _classify_health(
            enabled,
            r["failed_count"] or 0,
            r["last_checked"] or "",
            r["last_status"] or "",
            r["last_speed_kbps"] or 0,
            stored,
        )
        label, cls = HEALTH_LABEL.get(health, ("未知", "muted"))
        # 停用的桶把「为什么停用」单独带出来，前端才能显示 已停用（鉴权失败）
        reason = ""
        if health == "disabled" and stored and stored != "ok":
            reason = HEALTH_LABEL.get(stored, ("", ""))[0]
        elif not enabled and health in FAULT_LEVELS:
            # 自动停用的故障桶：「健康」列已经红了，这里补一句说明它同时被停用了
            reason = "已自动停用（不再接新图）"
        out.append(
            {
                "id": r["id"],
                "label": r["label"],
                "account_id_masked": ("*" + r["account_id"][-4:]) if len(r["account_id"]) >= 4 else "",
                "access_key_id_masked": ("*" + r["access_key_id"][-4:]) if len(r["access_key_id"]) >= 4 else "",
                "bucket": r["bucket"],
                "endpoint": r["endpoint"],
                "public_base_url": r["public_base_url"],
                "path_style": bool(r["path_style"]),
                "enabled": enabled,
                "created_at": r["created_at"],
                "failed_count": r["failed_count"],
                "last_checked": r["last_checked"],
                "last_status": r["last_status"],
                "last_speed_kbps": r["last_speed_kbps"] or 0,
                "last_ttfb_ms": r["last_ttfb_ms"] or 0,
                "health": health,
                "health_label": label,
                "health_cls": cls,
                "health_reason": reason,
                "severity": HEALTH_SEVERITY.get(health, 99),
                "broken": health in ("auth", "unreachable", "probe_failed"),
                "check_interval_min": r["check_interval_min"] or 0,
                "expire_days": r["expire_days"] or 0,
                "ops_month": ops.get(r["id"], {"class_a": 0, "class_b": 0}),
                "platform_count": counts.get(r["id"], {}).get("count", 0),
                "platform_bytes": r["used"],
            }
        )
    return out


def _bucket_values(b: BucketIn) -> tuple:
    return (
        b.label.strip(),
        b.account_id.strip(),
        b.access_key_id.strip(),
        b.secret_access_key.strip(),
        b.bucket.strip(),
        b.endpoint.strip(),
        b.public_base_url.strip().rstrip("/"),
        1 if b.path_style else 0,
        1 if b.enabled else 0,
        int(b.check_interval_min or 0),
        int(b.expire_days or 0),
    )


@app.post("/api/buckets")
def add_bucket(b: BucketIn, _=Depends(auth)):
    b.label = b.label.strip()
    if not b.label or not b.access_key_id or not b.secret_access_key or not b.bucket:
        raise HTTPException(400, "label / access_key_id / secret_access_key / bucket 必填")
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM buckets WHERE label=?", (b.label,)).fetchone()
        if exists:
            raise HTTPException(409, f"名称 {b.label} 已存在")
        bid = insert_returning_id(
            conn,
            """INSERT INTO buckets(label,account_id,access_key_id,secret_access_key,bucket,
               endpoint,public_base_url,path_style,enabled,check_interval_min,expire_days)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            _bucket_values(b),
        )
    return {"id": bid}


@app.post("/api/buckets/bulk")
def bulk_add(payload: BulkIn, _=Depends(auth)):
    added = []
    skipped = []
    with db() as conn:
        for b in payload.buckets:
            b.label = b.label.strip()
            if not b.label or not b.bucket or not b.access_key_id or not b.secret_access_key:
                skipped.append({"label": b.label, "reason": "缺少必填字段"})
                continue
            if conn.execute("SELECT 1 FROM buckets WHERE label=?", (b.label,)).fetchone():
                skipped.append({"label": b.label, "reason": "名称已存在"})
                continue
            conn.execute(
                """INSERT INTO buckets(label,account_id,access_key_id,secret_access_key,bucket,
                   endpoint,public_base_url,path_style,enabled,check_interval_min,expire_days)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                _bucket_values(b),
            )
            added.append(b.label)
    return {"added": added, "skipped": skipped}


@app.put("/api/buckets/{bid}")
def update_bucket(bid: int, b: BucketIn, _=Depends(auth)):
    with db() as conn:
        row = conn.execute("SELECT * FROM buckets WHERE id=?", (bid,)).fetchone()
        if not row:
            raise HTTPException(404, "桶不存在")
        dup = conn.execute("SELECT 1 FROM buckets WHERE label=? AND id!=?", (b.label, bid)).fetchone()
        if dup:
            raise HTTPException(409, f"名称 {b.label} 已存在")
        conn.execute(
            """UPDATE buckets SET label=?, account_id=?, access_key_id=?, secret_access_key=?,
               bucket=?, endpoint=?, public_base_url=?, path_style=?, enabled=?, check_interval_min=?,
               expire_days=?, last_health=? WHERE id=?""",
            (
                b.label.strip(),
                b.account_id.strip() or row["account_id"],
                b.access_key_id.strip() or row["access_key_id"],
                b.secret_access_key.strip() or row["secret_access_key"],
                b.bucket.strip(),
                b.endpoint.strip(),
                b.public_base_url.strip().rstrip("/"),
                1 if b.path_style else 0,
                1 if b.enabled else 0,
                int(b.check_interval_min or 0),
                int(b.expire_days or 0),
                # 用户手动停用 → 清掉自动写入的故障结论，让它显示成灰色「已停用」
                # （不然手动关掉一个曾经鉴权失败的桶，会永远标红，看着像还在出事）
                "" if not b.enabled else (row["last_health"] or ""),
                bid,
            ),
        )
    return {"ok": True}


@app.get("/api/cf-accounts")
def cloudflare_accounts(_=Depends(auth)):
    from cfcredentials import CredentialError, list_credentials
    try:
        return list_credentials()
    except CredentialError:
        raise HTTPException(503, "Cloudflare 凭据加密配置不可用") from None


@app.post("/api/cf-accounts")
def save_cloudflare_account(p: CloudflareAccountIn, _=Depends(auth)):
    from cfcredentials import CredentialError, get_credentials, upsert
    account_id = p.account_id.strip().lower()
    if len(account_id) != 32 or any(c not in '0123456789abcdef' for c in account_id):
        raise HTTPException(400, "Account ID 格式无效")
    try:
        old = get_credentials(account_id)
        email = (p.email or '').strip() if p.email is not None else (old or {}).get('email', '')
        # Preserve both keys for storage. A newly provided token selects token-only
        # control-plane auth by clearing the older Global Key.
        global_key = p.global_key
        api_token = p.api_token
        if api_token and global_key is None:
            global_key = ''
        final_global = bool(global_key) if global_key is not None else bool(old and old['has_global_api_key'])
        final_token = bool(api_token) if api_token is not None else bool(old and old['has_api_token'])
        if not final_global and not final_token:
            raise HTTPException(400, "请提供 Cloudflare 凭据")
        if final_global and not email:
            raise HTTPException(400, "Global API Key 需要邮箱")
        upsert(account_id, email, global_key, api_token)
        return {"status": "ok", "message": "账号凭据已加密保存"}
    except CredentialError:
        raise HTTPException(503, "Cloudflare 凭据加密配置不可用") from None


def secret_response(data):
    return JSONResponse(data, headers={"Cache-Control": "no-store, private", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"})


@app.get("/api/dnshe-accounts")
def list_dnshe_accounts(_=Depends(auth)):
    from dnscredentials import CredentialError, list_credentials
    try:
        return secret_response(list_credentials())
    except CredentialError:
        raise HTTPException(503, "DNSHE 凭据加密配置不可用") from None


@app.post("/api/dnshe-accounts")
def save_dnshe_account(p: DNSHEAccountIn, _=Depends(auth)):
    from dnscredentials import CredentialError, get_credentials, upsert, use_credentials
    name = p.name.strip()
    if not name or len(name) > 100 or '/' in name:
        raise HTTPException(400, "名称无效")
    try:
        old = get_credentials(name)
        api_key, api_secret = p.api_key or '', p.api_secret or ''
        if old and (not api_key or not api_secret):
            with use_credentials(name) as existing:
                api_key = api_key or existing['api_key']
                api_secret = api_secret or existing['api_secret']
        if not api_key or not api_secret:
            raise HTTPException(400, "新增 DNSHE 凭据时需要 Key 和 Secret")
        upsert(name, api_key, api_secret)
        return {"status": "ok", "message": "DNSHE 凭据已加密保存"}
    except CredentialError:
        raise HTTPException(503, "DNSHE 凭据加密配置不可用") from None


@app.delete("/api/dnshe-accounts/{name}")
def delete_dnshe_account(name: str, _=Depends(auth)):
    from dnscredentials import CredentialError, delete_credentials
    try:
        delete_credentials(name)
        return {"status": "ok"}
    except CredentialError:
        raise HTTPException(503, "DNSHE 凭据加密配置不可用") from None


@app.post("/api/dnshe-accounts/{name}/reveal")
def reveal_dnshe_account(name: str, _=Depends(auth)):
    from dnscredentials import CredentialError, use_credentials
    try:
        with use_credentials(name) as values:
            return secret_response(dict(values))
    except KeyError:
        raise HTTPException(404, "DNSHE 账号不存在") from None
    except CredentialError:
        raise HTTPException(503, "DNSHE 凭据加密配置不可用") from None


@app.post("/api/cf-accounts/{account_id}/reveal")
def reveal_cloudflare_account(account_id: str, _=Depends(auth)):
    from cfcredentials import CredentialError, use_credentials
    try:
        with use_credentials(account_id.strip().lower()) as values:
            return secret_response(dict(values))
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except CredentialError:
        raise HTTPException(503, "Cloudflare 凭据加密配置不可用") from None


@app.post("/api/buckets/{bid}/credentials/reveal")
def reveal_bucket_credentials(bid: int, _=Depends(auth)):
    with db() as conn:
        row = conn.execute("SELECT account_id, access_key_id, secret_access_key, bucket, endpoint, public_base_url FROM buckets WHERE id=?", (bid,)).fetchone()
    if not row:
        raise HTTPException(404, "桶不存在")
    return secret_response(dict(row))


@app.delete("/api/cf-accounts/{account_id}")
def remove_cloudflare_account(account_id: str, _=Depends(auth)):
    from cfcredentials import CredentialError, delete_credentials
    try:
        delete_credentials(account_id.strip().lower())
        return {"status": "ok", "message": "本系统中的凭据已删除，请另在 Cloudflare 撤销"}
    except CredentialError:
        raise HTTPException(503, "Cloudflare 凭据加密配置不可用") from None


@app.post("/api/buckets/{bid}/transformations/enable")
def enable_bucket_transformations(bid: int, _=Depends(auth)):
    from cfcredentials import CredentialError, use_credentials
    from cfprovision import CF
    with db() as conn:
        row = conn.execute("SELECT account_id, bucket, public_base_url FROM buckets WHERE id=?", (bid,)).fetchone()
    if not row:
        raise HTTPException(404, "桶不存在")
    account_id = (row['account_id'] or '').strip().lower()
    try:
        parsed = urlsplit(row['public_base_url'] or '')
        host = (parsed.hostname or '').rstrip('.').lower()
    except ValueError:
        raise HTTPException(400, "公开域名格式无效") from None
    if not account_id or parsed.scheme != 'https' or not host or host.endswith('.r2.dev') or parsed.username or parsed.password or parsed.path not in ('', '/'):
        raise HTTPException(400, "需要有效的账号 ID 和 HTTPS 自定义域名")
    try:
        with use_credentials(account_id) as creds:
            cf = CF(creds['email'] or '', creds['global_api_key'] or '', creds['api_token'] or '')
            # Verify the hostname is attached to this exact R2 bucket, not merely a matching name.
            domains = cf._req('GET', f"/accounts/{quote(account_id, safe='')}/r2/buckets/{quote(row['bucket'], safe='')}/domains/custom") or {}
            if not any((d.get('domain') or '').rstrip('.').lower() == host and d.get('enabled') for d in domains.get('domains', [])):
                raise HTTPException(400, "该域名未绑定到此桶或未启用")
            matches = []
            parts = host.split('.')
            for index in range(len(parts) - 1):
                name = '.'.join(parts[index:])
                zones = cf._req('GET', '/zones?name=' + quote(name, safe='') + '&per_page=50') or []
                matches += [z for z in zones if (z.get('name') or '').lower().rstrip('.') == name and (z.get('account') or {}).get('id') == account_id]
            if not matches:
                raise HTTPException(400, "无法确认此账号下的域名 Zone")
            best = max(len(z['name']) for z in matches)
            matches = [z for z in matches if len(z['name']) == best]
            if len(matches) != 1:
                raise HTTPException(400, "域名 Zone 不唯一")
            zone = cf.zone_get(matches[0]['id'])
            if (zone.get('account') or {}).get('id') != account_id or (zone.get('name') or '').lower().rstrip('.') != matches[0]['name'].lower().rstrip('.') or zone.get('status') != 'active':
                raise HTTPException(400, "Zone 归属或状态无法确认")
            result = cf.enable_image_transformations(zone['id']) or {}
            if result.get('value') != 'on':
                raise HTTPException(502, "Cloudflare 未确认开启")
            return {"status": "enabled", "message": "Zone 图片转换已开启，实际可用性仍需验证"}
    except HTTPException:
        raise
    except KeyError:
        raise HTTPException(400, "请先保存该桶所属账号的 Cloudflare 凭据") from None
    except CredentialError:
        raise HTTPException(503, "Cloudflare 凭据加密配置不可用") from None
    except Exception:
        raise HTTPException(502, "Cloudflare 请求失败，请检查账号凭据、权限与域名设置") from None


@app.post("/api/buckets/provision")
async def provision_bucket(p: ProvisionIn, _=Depends(auth)):
    """Auto-onboard one CF account: (DNSHE domain) → CF zone → bucket → custom domain → token → S3 creds → insert.
    Long-running (waits for zone activation); run in thread. Progress goes to server log."""
    from cfprovision import CFError, provision

    p.label = p.label.strip()
    if not p.label or not p.cf_email or not p.cf_global_key:
        raise HTTPException(400, "label / cf_email / cf_global_key 必填")
    with db() as conn:
        if conn.execute("SELECT 1 FROM buckets WHERE label=?", (p.label,)).fetchone():
            raise HTTPException(409, f"名称 {p.label} 已存在")

    # Allow referencing a saved DNSHE credential instead of pasting secrets again.
    if p.dnshe_credential_name and not (p.dnshe_api_key and p.dnshe_api_secret):
        from dnscredentials import CredentialError, use_credentials
        try:
            with use_credentials(p.dnshe_credential_name.strip()) as saved:
                p.dnshe_api_key, p.dnshe_api_secret = saved['api_key'], saved['api_secret']
        except KeyError:
            raise HTTPException(400, "指定的 DNSHE 凭据不存在") from None
        except CredentialError:
            raise HTTPException(503, "DNSHE 凭据加密配置不可用") from None

    def run():
        return provision(p.model_dump(), on_progress=lambda m: None)

    try:
        r = await asyncio.to_thread(run)
    except CFError as e:
        raise HTTPException(502, f"开通失败: {str(e)[:300]}")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"开通失败: {str(e)[:300]}")

    with db() as conn:
        bid = insert_returning_id(
            conn,
            """INSERT INTO buckets(label,account_id,access_key_id,secret_access_key,bucket,
               endpoint,public_base_url,path_style,enabled,check_interval_min)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (r["label"], r["account_id"], r["access_key_id"], r["secret_access_key"], r["bucket"], r["endpoint"],
             r["public_base_url"], 1, 1, 0),
        )
    return {"id": bid, **{k: v for k, v in r.items() if k not in ("secret_access_key", "access_key_id")}}


@app.delete("/api/buckets/{bid}")
def delete_bucket(bid: int, purge: bool = Query(False), _=Depends(auth)):
    from botocore.exceptions import ClientError

    with db() as conn:
        row = conn.execute("SELECT * FROM buckets WHERE id=?", (bid,)).fetchone()
        if not row:
            raise HTTPException(404, "桶不存在")
        deleted_objects = 0
        if purge:
            client = make_client(row)
            paginator = client.get_paginator("list_objects_v2")
            try:
                for page in paginator.paginate(Bucket=row["bucket"]):
                    objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                    if objs:
                        client.delete_objects(Bucket=row["bucket"], Delete={"Objects": objs, "Quiet": True})
                        deleted_objects += len(objs)
            except ClientError as e:
                raise HTTPException(502, f"清空远端失败: {e.response.get('Error', {}).get('Code', '')}")
            conn.execute("DELETE FROM images WHERE bucket_id=?", (bid,))
        conn.execute("DELETE FROM buckets WHERE id=?", (bid,))
    return {"ok": True, "purged_objects": deleted_objects}


@app.post("/api/buckets/{bid}/test")
def test_bucket(bid: int, _=Depends(auth)):
    with db() as conn:
        row = conn.execute("SELECT * FROM buckets WHERE id=?", (bid,)).fetchone()
    if not row:
        raise HTTPException(404, "桶不存在")
    return head_bucket(row)


@app.get("/api/buckets/{bid}/stats")
def stats_bucket(bid: int, _=Depends(auth)):
    with db() as conn:
        row = conn.execute("SELECT * FROM buckets WHERE id=?", (bid,)).fetchone()
    if not row:
        raise HTTPException(404, "桶不存在")
    try:
        return bucket_stats(row)
    except Exception as e:
        raise HTTPException(502, f"统计失败: {str(e)[:300]}")


@app.post("/upload")
async def upload(
    request: Request,
    file: UploadFile = File(...),
    bucket: Optional[str] = Query(None),
    _=Depends(auth_upload),
):
    data = await file.read()
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"文件超过 {MAX_UPLOAD_MB}MB 限制")
    if not data:
        raise HTTPException(400, "空文件")
    content_type = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    base = PUBLIC_BASE or str(request.base_url).rstrip("/")
    return await asyncio.to_thread(
        _do_upload_sync, data, os.path.basename(file.filename or ""), content_type, base, bucket
    )


SMART_THRESHOLD_MB = float(os.environ.get("SMART_THRESHOLD_MB", "1"))
SMART_ENABLED = os.environ.get("SMART_UPLOAD", "1") != "0"


@app.post("/smart_upload")
async def smart_upload(
    request: Request,
    bucket: Optional[str] = Query(None),
    filename: str = Query(""),
    content_type: str = Query(""),
    mode: str = Query("auto"),  # auto | direct | proxy
    _=Depends(auth_upload),
):
    """统一入口：小文件走服务器中转（multipart 一次搞定），大文件 307 重定向到预签名直传。

    用法：把**原始字节**作为请求体 PUT/POST 过来（不是 multipart），跟随 307 时
    客户端会把整个字节体重新发往 R2 —— requests/httpx 默认行为即正确。
    返回结构与 /upload 完全一致。
    """
    data = await request.body()
    if not data:
        raise HTTPException(400, "空文件（原始字节作为请求体，非 multipart）")
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"文件超过 {MAX_UPLOAD_MB}MB 限制")
    base = PUBLIC_BASE or str(request.base_url).rstrip("/")
    ctype = request.headers.get("Content-Type", "")
    if not ctype or ctype.startswith("multipart/") or ctype == "application/x-www-form-urlencoded":
        ctype = content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    fname = os.path.basename(filename or "")

    use_direct = mode == "direct" or (mode == "auto" and SMART_ENABLED and len(data) >= SMART_THRESHOLD_MB * 1024 * 1024)
    if use_direct:
        presign_result = _presign_core(fname, len(data), ctype, bucket, base)
        if request.query_params.get("redirect") == "1":
            # HTTP-native mode: 307, standards-compliant clients (requests/httpx/curl -L) re-PUT to R2.
            from fastapi.responses import Response

            resp = Response(status_code=307)
            resp.headers["Location"] = presign_result["upload_url"]
            resp.headers["X-R2Hub-Key"] = presign_result["key"]
            resp.headers["X-R2Hub-Short-Url"] = presign_result["short_url"]
            resp.headers["X-R2Hub-Url"] = presign_result["url"]
            resp.headers["X-R2Hub-Bucket"] = presign_result["bucket"]
            resp.headers["Access-Control-Expose-Headers"] = "Location, X-R2Hub-Key, X-R2Hub-Short-Url, X-R2Hub-Url, X-R2Hub-Bucket"
            return resp
        # default: two-step JSON (works with EVERY http client) — client PUTs bytes to upload_url itself
        return presign_result
    return await asyncio.to_thread(_do_upload_sync, data, fname, ctype, base, bucket)


def _presign_core(filename: str, size: int, content_type: str, bucket_param: Optional[str], base: str) -> dict:
    """Shared presign logic (used by /api/presign and /smart_upload)."""
    max_bytes = MAX_BUCKET_GB * 1024**3
    with db() as conn:
        try:
            candidates = get_candidates(conn, bucket_param)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        target = None
        for cand in candidates:
            if cand["failed_count"] >= UNHEALTHY_FAILS:
                continue
            if cand["used"] + max(size, 0) >= max_bytes:
                continue
            target = cand
            break
        if target is None:
            raise HTTPException(502, "没有可用容量的桶，请接入新账号")
        key = gen_key(filename, content_type)
        params: dict = {"Bucket": target["bucket"], "Key": key, "CacheControl": IMMUTABLE_CACHE}
        if content_type:
            params["ContentType"] = content_type
        try:
            upload_url = make_client(target).generate_presigned_url("put_object", Params=params, ExpiresIn=900)
        except Exception as e:
            import logging

            logging.getLogger("uvicorn.error").warning(f"presign failed bucket={target['label']}: {e!r}")
            raise HTTPException(502, f"生成签名失败: {str(e)[:300]}")
        image_id = insert_returning_id(
            conn,
            "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES(?,?,?,?,?)",
            (target["id"], key, os.path.basename(filename or key), max(size, 0), content_type),
        )
    url = direct_url(target, key, base)
    return {
        "id": image_id,
        "upload_url": upload_url,
        "expires_in": 900,
        "method": "PUT",
        "url": url,
        "short_url": f"{base}/b/{key}",
        "bucket": target["label"],
        "key": key,
    }


def _do_upload_sync(
    data: bytes,
    filename: str,
    content_type: str,
    base: str,
    bucket_param: Optional[str],
) -> dict:
    max_bytes = MAX_BUCKET_GB * 1024**3
    with db() as conn:
        try:
            candidates = get_candidates(conn, bucket_param)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        explicit = bool(bucket_param)
        target = None
        key = None
        last_err = ""
        for cand in candidates:
            if not explicit:
                if cand["failed_count"] >= UNHEALTHY_FAILS:
                    continue
                if cand["used"] >= max_bytes:
                    continue
            key = gen_key(filename, content_type)
            try:
                make_client(cand).put_object(
                    Bucket=cand["bucket"],
                    Key=key,
                    Body=data,
                    ContentType=content_type,
                    CacheControl=IMMUTABLE_CACHE,
                )
                op_incr_conn(conn, cand["id"], "class_a")  # PutObject = Class A (same txn, no cross-connection)
            except Exception as e:
                conn.execute("UPDATE buckets SET failed_count=failed_count+1 WHERE id=?", (cand["id"],))
                last_err = f"{cand['label']}: {str(e)[:200]}"
                continue
            conn.execute("UPDATE buckets SET failed_count=0 WHERE id=?", (cand["id"],))
            target = cand
            break
        if target is None:
            detail = (
                f"指定桶 {bucket_param} 上传失败: {last_err}" if explicit else f"所有候选桶均不可用。最后错误: {last_err}"
            )
            raise HTTPException(502, detail)
        image_id = insert_returning_id(
            conn,
            "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES(?,?,?,?,?)",
            (target["id"], key, filename or os.path.basename(key), len(data), content_type),
        )
    url = direct_url(target, key, base)
    return {
        "id": image_id,
        "url": url,
        "short_url": f"{base}/b/{key}",
        "proxied_url": f"{base}/f/{target['label']}/{key}",
        "bucket": target["label"],
        "key": key,
        "size": len(data),
        "filename": filename,
    }


class PresignIn(BaseModel):
    filename: str = ""
    size: int = 0
    content_type: str = ""
    bucket: Optional[str] = None


@app.post("/api/presign")
def presign(p: PresignIn, request: Request, _=Depends(auth_upload)):
    if p.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"文件超过 {MAX_UPLOAD_MB}MB 限制")
    base = PUBLIC_BASE or str(request.base_url).rstrip("/")
    content_type = p.content_type or mimetypes.guess_type(p.filename)[0] or ""
    return _presign_core(p.filename, p.size, content_type, p.bucket, base)


class PresignConfirmIn(BaseModel):
    key: str
    size: int = 0


@app.post("/api/presign/confirm")
def presign_confirm(p: PresignConfirmIn, _=Depends(auth_upload)):
    with db() as conn:
        row = conn.execute(
            "SELECT id FROM images WHERE key=? ORDER BY id DESC LIMIT 1", (p.key,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "记录不存在")
        if p.size > 0:
            conn.execute("UPDATE images SET size=? WHERE id=?", (p.size, row["id"]))
    return {"ok": True}


@app.get("/api/images")
def list_images(
    bucket: Optional[str] = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _=Depends(auth),
):
    where = ""
    params: list = []
    if bucket:
        where = "WHERE b.label=? OR CAST(b.id AS TEXT)=?"
        params = [bucket, bucket]
    with db() as conn:
        rows = conn.execute(
            f"""SELECT i.id, i.key, i.filename, i.size, i.content_type, i.created_at,
                       b.label AS bucket_label, b.public_base_url
                FROM images i JOIN buckets b ON b.id=i.bucket_id
                {where} ORDER BY i.id DESC LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) n FROM images i JOIN buckets b ON b.id=i.bucket_id {where}", params
        ).fetchone()["n"]
    return {"total": total, "items": [dict(r) for r in rows]}


@app.delete("/api/images/{image_id}")
def delete_image(image_id: int, _=Depends(auth)):
    with db() as conn:
        row = conn.execute(
            """SELECT i.*, b.bucket AS bucket_name FROM images i
               JOIN buckets b ON b.id=i.bucket_id WHERE i.id=?""",
            (image_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "记录不存在")
        target = conn.execute("SELECT * FROM buckets WHERE id=?", (row["bucket_id"],)).fetchone()
        try:
            make_client(target).delete_object(Bucket=target["bucket"], Key=row["key"])
        except Exception as e:
            raise HTTPException(502, f"删除远端对象失败: {str(e)[:300]}")
        conn.execute("DELETE FROM images WHERE id=?", (image_id,))
    return {"ok": True}


def _serve_object(row, key: str, request: Request):
    """把桶内对象流给客户端，完整支持 Range / HEAD / ETag。

    - 透传客户端 Range → R2 返回 206，客户端可断点续传（重试不再从 0 开始）
    - 无 Range → 200 全量
    - Range 越界 → 416
    - 附带 Accept-Ranges / Content-Range / ETag，让浏览器与下载器都能正确续传
    """
    params = {"Bucket": row["bucket"], "Key": key}
    rng = request.headers.get("range")
    if rng:
        params["Range"] = rng

    try:
        obj = make_client(row).get_object(**params)
        op_incr(row["id"], "class_b")  # GetObject = Class B（边缘 MISS 才会到这里）
    except ClientError as e:
        code = (e.response or {}).get("Error", {}).get("Code", "")
        if code in ("InvalidRange", "416"):
            raise HTTPException(416, "请求范围超出对象大小")
        raise HTTPException(404, "对象不存在或不可访问")
    except Exception:
        raise HTTPException(404, "对象不存在或不可访问")

    ct = obj.get("ContentType") or mimetypes.guess_type(key)[0] or "application/octet-stream"
    status = 200
    headers = {
        "Cache-Control": IMMUTABLE_CACHE,
        "Accept-Ranges": "bytes",
        "Content-Length": str(obj["ContentLength"]),
    }
    if obj.get("ContentRange"):
        headers["Content-Range"] = obj["ContentRange"]
        status = 206
    if obj.get("ETag"):
        headers["ETag"] = obj["ETag"]
    if obj.get("LastModified"):
        headers["Last-Modified"] = obj["LastModified"].strftime("%a, %d %b %Y %H:%M:%S GMT")

    if request.method == "HEAD":
        return Response(status_code=status, media_type=ct, headers=headers)

    return StreamingResponse(
        obj["Body"].iter_chunks(65536),
        status_code=status,
        media_type=ct,
        headers=headers,
    )


@app.api_route("/b/{key:path}", methods=["GET", "HEAD"])
def short_link(key: str, request: Request):
    with db() as conn:
        row = conn.execute(
            """SELECT i.key AS ikey, b.id AS bid, b.public_base_url AS pub
               FROM images i JOIN buckets b ON b.id=i.bucket_id WHERE i.key=? ORDER BY i.id DESC LIMIT 1""",
            (key,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "文件不存在")
    pub = (row["pub"] or "").rstrip("/")
    if pub:
        return RedirectResponse(
            url=f"{pub}/{row['ikey']}",
            status_code=302,
            headers={"Cache-Control": "public, max-age=86400"},
        )
    with db() as conn:
        b = conn.execute("SELECT * FROM buckets WHERE id=?", (row["bid"],)).fetchone()
    if not b:
        raise HTTPException(404, "桶不存在")
    return _serve_object(b, row["ikey"], request)


@app.api_route("/f/{label}/{key:path}", methods=["GET", "HEAD"])
def fetch(label: str, key: str, request: Request):
    with db() as conn:
        row = conn.execute("SELECT * FROM buckets WHERE label=? OR CAST(id AS TEXT)=?", (label, label)).fetchone()
    if not row:
        raise HTTPException(404, "桶不存在")
    return _serve_object(row, key, request)


@app.get("/docs")
def docs_page():
    from fastapi.responses import FileResponse

    return FileResponse(os.path.join(os.path.dirname(__file__), "static", "docs.html"), media_type="text/html")


app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    workers = int(os.environ.get("WORKERS", "1"))
    port = int(os.environ.get("PORT", "8100"))
    if workers > 1:
        uvicorn.run("main:app", host="0.0.0.0", port=port, workers=workers)
    else:
        uvicorn.run(app, host="0.0.0.0", port=port)
