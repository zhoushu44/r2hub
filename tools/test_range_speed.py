#!/usr/bin/env python3
"""
r2hub 三处改动验证：
  1) /f/ 与 /b/ 的 Range 断点续传（206 / 416 / HEAD / Accept-Ranges）
  2) 健康检查的测速探针 speed_probe()
  3) 选桶的「慢桶二值闸」（不按速度排名，因为实测速度不可区分）

用 假 S3 客户端 + 真 SQLite，无需任何云端凭证即可跑。
    python tools/test_range_speed.py
"""
import os
import re
import sys
import time
import sqlite3
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="r2hub_test_")
os.environ.setdefault("ADMIN_TOKEN", "test-token")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ROOT)

import main  # noqa: E402
from db import db  # noqa: E402
from s3util import get_candidates  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# ---------------- 测试数据 ----------------
DATA = bytes((i * 37 + 11) % 256 for i in range(500000))   # 500000 字节，确定性内容
SIZE = len(DATA)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    if cond:
        PASS.append(name)
        print(f"  ✅ {name}")
    else:
        FAIL.append(name)
        print(f"  ❌ {name}  {extra}")


class FakeBody:
    def __init__(self, b):
        self._b = b

    def read(self):
        return self._b

    def iter_chunks(self, n):
        for i in range(0, len(self._b), n):
            yield self._b[i : i + n]


class FakeS3:
    """最小可用的 R2/S3 替身，正确实现 Range 语义"""

    def __init__(self, content, delay=0.0, fail_code=None, keys=("ok.png",), objects=None):
        self.content = content
        self.delay = delay
        self.fail_code = fail_code
        self.keys = set(keys)
        self.objects = dict(objects or {})   # key -> bytes，用于「多对象不同大小」的用例
        self.calls = []

    def head_bucket(self, Bucket):
        self.calls.append({"op": "head_bucket", "Bucket": Bucket})
        if self.fail_code:
            raise ClientError({"Error": {"Code": self.fail_code, "Message": "boom"}}, "HeadBucket")
        return {}

    def get_object(self, Bucket, Key, Range=None):
        self.calls.append({"Bucket": Bucket, "Key": Key, "Range": Range})
        if self.fail_code:
            raise ClientError({"Error": {"Code": self.fail_code, "Message": "boom"}}, "GetObject")
        if self.objects:
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
            body = self.objects[Key]
        else:
            if Key not in self.keys:
                raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
            body = self.content
        if self.delay:
            time.sleep(self.delay)

        resp = {
            "Body": FakeBody(body),
            "ContentLength": len(body),
            "ContentType": "image/png",
            "ETag": '"abcdef123456"',
        }
        if Range:
            m = re.match(r"bytes=(\d*)-(\d*)$", Range.strip())
            if not m:
                raise ClientError({"Error": {"Code": "InvalidRange"}}, "GetObject")
            s, e = m.group(1), m.group(2)
            if s == "":
                n = int(e or 0)
                start = max(len(body) - n, 0)
                end = len(body) - 1
            else:
                start = int(s)
                end = int(e) if e else len(body) - 1
                if start >= len(body):
                    raise ClientError({"Error": {"Code": "InvalidRange"}}, "GetObject")
                end = min(end, len(body) - 1)
            chunk = body[start : end + 1]
            resp.update(
                Body=FakeBody(chunk),
                ContentLength=len(chunk),
                ContentRange=f"bytes {start}-{end}/{len(body)}",
            )
        return resp

    def list_objects_v2(self, Bucket, MaxKeys=1, Prefix=None):
        self.calls.append({"op": "list_objects_v2", "Bucket": Bucket, "MaxKeys": MaxKeys})
        if self.fail_code:
            raise ClientError({"Error": {"Code": self.fail_code, "Message": "boom"}}, "ListObjectsV2")
        if self.objects:
            items = [{"Key": k, "Size": len(v)} for k, v in sorted(self.objects.items())]
        else:
            items = [{"Key": k, "Size": len(self.content)} for k in sorted(self.keys)]
        return {"Contents": items[:MaxKeys]}


def seed_bucket(label="test", pub="", speeds=(0, 20, 300)):
    """建桶 + 一张图，便于 /b/ 与选桶测试"""
    with db() as conn:
        ids = []
        for i, sp in enumerate(speeds, start=1):
            lb = label if i == 1 else f"{label}{i}"
            conn.execute(
                """INSERT OR REPLACE INTO buckets
                   (label, account_id, access_key_id, secret_access_key, bucket,
                    endpoint, public_base_url, path_style, enabled, last_speed_kbps)
                   VALUES (?,?,?,?,?,?,?,?,1,?)""",
                (lb, "acc", "AK", "SK", f"bucket-{lb}", "", pub if i == 1 else "", 1, sp),
            )
            row = conn.execute("SELECT id FROM buckets WHERE label=?", (lb,)).fetchone()
            ids.append(row["id"])
        conn.execute(
            "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES (?,?,?,?,?)",
            (ids[0], "ok.png", "ok.png", SIZE, "image/png"),
        )
    return ids


def main_test():
    print("=" * 70)
    print("1) Range / 断点续传（/f/ 与 /b/）")
    print("=" * 70)

    ids = seed_bucket(pub="")          # 不设 public_base_url → /b/ 走流式分支
    fake = FakeS3(DATA)
    main.make_client = lambda row: fake
    c = TestClient(main.app)

    # 1.1 全量
    r = c.get("/f/test/ok.png")
    check("GET 全量 → 200", r.status_code == 200, r.status_code)
    check("  body 完整", r.content == DATA, f"len={len(r.content)}")
    check("  Accept-Ranges: bytes", r.headers.get("accept-ranges") == "bytes", r.headers.get("accept-ranges"))
    check("  Content-Length 正确", r.headers.get("content-length") == str(SIZE), r.headers.get("content-length"))
    check("  Cache-Control = 1年 immutable", r.headers.get("cache-control") == main.IMMUTABLE_CACHE, r.headers.get("cache-control"))
    check("  带 ETag", r.headers.get("etag") == '"abcdef123456"', r.headers.get("etag"))
    check("  全量时无 Content-Range", "content-range" not in r.headers, r.headers.get("content-range"))

    # 1.2 Range 0-1023
    r = c.get("/f/test/ok.png", headers={"Range": "bytes=0-1023"})
    check("GET Range 0-1023 → 206", r.status_code == 206, r.status_code)
    check("  只有 1024 字节", len(r.content) == 1024, len(r.content))
    check("  Content-Range 正确", r.headers.get("content-range") == f"bytes 0-1023/{SIZE}", r.headers.get("content-range"))
    check("  内容切片正确", r.content == DATA[:1024], "内容不匹配")

    # 1.3 开放式 Range
    r = c.get("/f/test/ok.png", headers={"Range": "bytes=490000-"})
    check("GET Range 490000- → 206", r.status_code == 206, r.status_code)
    check("  尾部内容正确", r.content == DATA[490000:], f"len={len(r.content)}")

    # 1.4 后缀 Range
    r = c.get("/f/test/ok.png", headers={"Range": "bytes=-500"})
    check("GET Range -500（后缀）→ 206", r.status_code == 206, r.status_code)
    check("  末 500 字节正确", r.content == DATA[-500:], f"len={len(r.content)}")

    # 1.5 HEAD
    r = c.head("/f/test/ok.png")
    check("HEAD → 200", r.status_code == 200, r.status_code)
    check("  HEAD 无 body", r.content == b"", len(r.content))
    check("  HEAD 带 Content-Length", r.headers.get("content-length") == str(SIZE), r.headers.get("content-length"))
    r = c.head("/f/test/ok.png", headers={"Range": "bytes=0-1023"})
    check("HEAD + Range → 206", r.status_code == 206, r.status_code)
    check("  HEAD + Range 带 Content-Range", r.headers.get("content-range") == f"bytes 0-1023/{SIZE}", r.headers.get("content-range"))

    # 1.6 越界 → 416
    r = c.get("/f/test/ok.png", headers={"Range": f"bytes={SIZE + 9999}-"})
    check("越界 Range → 416", r.status_code == 416, r.status_code)

    # 1.7 不存在 → 404
    r = c.get("/f/test/missing.png")
    check("不存在的 key → 404", r.status_code == 404, r.status_code)

    # 1.8 ★ 真实续传场景：下 300000 断掉，再从 300000 续
    part1 = c.get("/f/test/ok.png", headers={"Range": f"bytes=0-299999"}).content
    part2 = c.get("/f/test/ok.png", headers={"Range": f"bytes=300000-"}).content
    check("★ 断点续传拼接 == 原图", part1 + part2 == DATA,
          f"{len(part1)}+{len(part2)} vs {SIZE}")

    # 1.9 /b/ 短链（无 public_base_url 时走同一流式分支）
    r = c.get("/b/ok.png", headers={"Range": "bytes=1000-1999"})
    check("/b/ 也支持 Range → 206", r.status_code == 206, r.status_code)
    check("  /b/ 切片正确", r.content == DATA[1000:2000], f"len={len(r.content)}")

    # 1.10 一次 Range 请求只打一次 R2（不该重复拉取）
    fake.calls.clear()
    c.get("/f/test/ok.png", headers={"Range": "bytes=0-99"})
    check("Range 请求只调 1 次 get_object", len(fake.calls) == 1, len(fake.calls))
    check("  Range 已透传给 R2", fake.calls and fake.calls[0]["Range"] == "bytes=0-99",
          fake.calls[0]["Range"] if fake.calls else None)

    print()
    print("=" * 70)
    print("2) 测速探针 speed_probe()")
    print("=" * 70)

    with db() as conn:
        row = conn.execute("SELECT * FROM buckets WHERE label='test'").fetchone()

    # 2.1 正常测速
    fast = FakeS3(DATA, delay=0.0)
    main.make_client = lambda r_: fast
    p = main.speed_probe(row)
    check("探针返回 kbps > 0", p["kbps"] > 0, p)
    check("探针返回 ttfb_ms >= 0", p["ttfb_ms"] >= 0, p)
    check("探针 message 含 KB/s", "KB/s" in p["message"], p["message"])
    check("探针只读 1 次且带 Range", len(fast.calls) == 1 and fast.calls[0]["Range"] is not None, fast.calls)
    check("探针 Range 大小 = SPEED_PROBE_BYTES",
          fast.calls[0]["Range"] == f"bytes=0-{main.SPEED_PROBE_BYTES - 1}", fast.calls[0]["Range"])

    # 2.2 慢桶 → 打 ⚠️ 标记
    slow = FakeS3(DATA, delay=0.6)          # 256KB / 0.6s ≈ 427KB/s? 不够慢
    main.make_client = lambda r_: FakeS3(DATA, delay=1.2)   # ≈ 213KB/s
    old_min = main.SPEED_MIN_KBPS
    main.SPEED_MIN_KBPS = 1000.0            # 人为抬高阈值以触发标记
    p = main.speed_probe(row)
    check("慢于阈值 → message 带 ⚠️", "⚠️" in p["message"], p["message"])
    main.SPEED_MIN_KBPS = old_min

    # 2.3 平台记录为空但 R2 里有对象 → 应走 list_objects_v2 兜底，仍能测出速度
    #     （语义更新：以前只看 DB 记录，DB 空就报「无对象可测」，会漏掉
    #       「记录丢了但桶里有图」的情况）
    with db() as conn:
        conn.execute("DELETE FROM images WHERE bucket_id=(SELECT id FROM buckets WHERE label='test2')")
        erow = conn.execute("SELECT * FROM buckets WHERE label='test2'").fetchone()
    main.make_client = lambda r_: FakeS3(DATA, keys=("only-in-r2.png",))
    p = main.speed_probe(erow)
    check("DB 无记录但 R2 有对象 → 兜底测出速度", p["kbps"] > 0, p["message"])

    # 2.4 S3 报错 → 测速失败但不抛异常
    main.make_client = lambda r_: FakeS3(DATA, fail_code="AccessDenied")
    p = main.speed_probe(row)
    check("S3 报错 → 返回「测速失败」而不抛异常", "测速失败" in p["message"], p["message"])
    check("  kbps 归零", p["kbps"] == 0, p["kbps"])

    # 2.5 ★ 最新记录是失效记录（R2 里没有这个 key）→ 应跳过它继续测，不能误判桶坏
    #     这正是生产上遇到的情况：DB 里有历史上传失败留下的空记录
    with db() as conn:
        conn.execute(
            "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES (?,?,?,?,?)",
            (row["id"], "ghost-1.png", "ghost-1.png", 1234, "image/png"),
        )
        conn.execute(
            "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES (?,?,?,?,?)",
            (row["id"], "ghost-2.png", "ghost-2.png", 1234, "image/png"),
        )
    stale = FakeS3(DATA, keys=("ok.png",))       # R2 里只有 ok.png，ghost-* 都不存在
    main.make_client = lambda r_: stale
    p = main.speed_probe(row)
    check("★ 最新记录失效 → 自动跳过，仍测出速度", p["kbps"] > 0, p["message"])
    check("  跳过 2 个失效记录并写明", "跳过2个失效记录" in p["message"], p["message"])
    check("  最终测的是真实存在的 key",
          [c["Key"] for c in stale.calls if "Key" in c][-1] == "ok.png",
          [c.get("Key") for c in stale.calls])

    # 2.6 记录全失效 → 退回 list_objects_v2 找一个真实对象兜底
    with db() as conn:
        conn.execute("DELETE FROM images WHERE bucket_id=? AND key='ok.png'", (row["id"],))
    fallback = FakeS3(DATA, keys=("real-object.png",))
    main.make_client = lambda r_: fallback
    p = main.speed_probe(row)
    check("★ 记录全失效 → 用 list_objects_v2 兜底测速", p["kbps"] > 0, p["message"])
    ops = [c.get("op") for c in fallback.calls if c.get("op")]
    check("  兜底确实调了 list_objects_v2", "list_objects_v2" in ops, ops)
    check("  兜底测的是列出来的对象",
          [c["Key"] for c in fallback.calls if "Key" in c][-1] == "real-object.png",
          [c.get("Key") for c in fallback.calls])

    # 2.7 桶里真的没有任何对象 → 无对象可测（不是故障）
    with db() as conn:
        conn.execute("DELETE FROM images WHERE bucket_id=?", (row["id"],))
    main.make_client = lambda r_: FakeS3(DATA, keys=())
    p = main.speed_probe(row)
    check("桶内真的没对象 → 「无对象可测」", "无对象可测" in p["message"], p["message"])
    check("  不算故障（kbps=0 但消息明确）", p["kbps"] == 0, p["kbps"])

    # 2.8 ★ 兜底要挑「最大的对象」，不能拿几十字节的小图算吞吐
    #     生产上就踩过：兜底拿到 70B 的 hello.png，算出 0.1KB/s，把正常桶判成慢桶
    tiny = b"x" * 70
    big = b"y" * (256 * 1024)
    main.make_client = lambda r_: FakeS3(DATA, objects={"a-tiny.png": tiny, "z-big.png": big})
    p = main.speed_probe(row)
    check("★ 兜底挑最大对象（不是字典序第一）", p["kbps"] > 0, p["message"])
    check("  未因小图被判定为 insufficient", not p.get("insufficient"), p)

    # 2.9 桶里只有小图 → 测不出速度，标记 insufficient（调用方不该据此判故障）
    main.make_client = lambda r_: FakeS3(DATA, objects={"only-tiny.png": tiny})
    p = main.speed_probe(row)
    check("只有小图 → insufficient=True", p.get("insufficient") is True, p)
    check("  消息写明对象过小", "对象过小" in p["message"], p["message"])
    check("  kbps 归零（不给出误导性速度）", p["kbps"] == 0, p["kbps"])

    # 2.10 巡检链路：只有小图的桶不能因此被判成 probe_failed
    with db() as conn:
        conn.execute(
            "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES (?,?,?,?,?)",
            (row["id"], "only-tiny.png", "only-tiny.png", len(tiny), "image/png"),
        )
    main.make_client = lambda r_: FakeS3(DATA, objects={"only-tiny.png": tiny})
    _orig_head = main.head_bucket
    main.head_bucket = lambda r: {"ok": True, "message": "连接成功"}   # head_bucket 在 s3util 里，单独打桩
    main._check_all_sync()
    main.head_bucket = _orig_head
    with db() as conn:
        rc = conn.execute("SELECT last_health,last_status FROM buckets WHERE label='test'").fetchone()
    check("★ 只有小图的桶巡检后 health=ok（不误报）", rc["last_health"] == "ok", rc["last_health"])
    check("  状态里能看到「对象过小」", "对象过小" in (rc["last_status"] or ""), rc["last_status"])

    # 复原：给 test 桶放回一张正常图
    with db() as conn:
        conn.execute("DELETE FROM images WHERE bucket_id=?", (row["id"],))
        conn.execute(
            "INSERT INTO images(bucket_id,key,filename,size,content_type) VALUES (?,?,?,?,?)",
            (row["id"], "ok.png", "ok.png", len(DATA), "image/png"),
        )
        conn.execute("UPDATE buckets SET failed_count=0, enabled=1 WHERE id=?", (row["id"],))

    print()
    print("=" * 70)
    print("3) 选桶：确认速度不参与选路（已按实测数据移除排序）")
    print("=" * 70)

    with db() as conn:
        # 人为制造极端速度差：id1=500(快) id2=1(极慢) id3=300(正常)
        conn.execute("UPDATE buckets SET last_speed_kbps=500 WHERE label='test'")
        conn.execute("UPDATE buckets SET last_speed_kbps=1   WHERE label='test2'")
        conn.execute("UPDATE buckets SET last_speed_kbps=300 WHERE label='test3'")
        rows = conn.execute("SELECT id,label,last_speed_kbps FROM buckets ORDER BY id").fetchall()
        print("  桶配置: " + ", ".join(f"{r['label']}(id={r['id']},speed={r['last_speed_kbps']})" for r in rows))
        cands = get_candidates(conn)
    labels = [r["label"] for r in cands]
    print(f"  选桶顺序: {labels}")
    check("★ 选桶顺序 = 纯 id 顺序（速度完全不参与）", labels == ["test", "test2", "test3"], labels)
    check("  极慢桶(id2, 1KB/s) 没有被踢到最后", labels.index("test2") == 1, labels)

    with db() as conn:
        one = get_candidates(conn, explicit="test2")
    check("explicit 指定桶仍按指定返回", len(one) == 1 and one[0]["label"] == "test2", [r["label"] for r in one])

    print()
    print("=" * 70)
    print("4) 坏桶分级 + 后台展示（/api/buckets）")
    print("=" * 70)

    c2 = TestClient(main.app)
    H = {"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]}

    def set_bucket(label, **kw):
        sets = ", ".join(f"{k}=?" for k in kw)
        with db() as conn:
            conn.execute(f"UPDATE buckets SET {sets} WHERE label=?", (*kw.values(), label))

    # 4.1 正常
    set_bucket("test", enabled=1, failed_count=0, last_checked="2026-12-04 15:00:00",
               last_status="ok", last_speed_kbps=340, last_health="ok")
    # 4.2 鉴权失败
    set_bucket("test2", enabled=1, failed_count=1, last_checked="2026-12-04 15:00:00",
               last_status="401 Unauthorized", last_speed_kbps=0, last_health="auth")
    # 4.3 能连不能下
    set_bucket("test3", enabled=1, failed_count=0, last_checked="2026-12-04 15:00:00",
               last_status="ok | 测速失败: timeout", last_speed_kbps=0, last_health="probe_failed")

    r = c2.get("/api/buckets", headers=H)
    check("GET /api/buckets → 200", r.status_code == 200, r.status_code)
    data = {b["label"]: b for b in r.json()}
    check("返回 3 个桶", len(data) == 3, list(data))
    check("正常桶 health=ok", data["test"]["health"] == "ok", data["test"]["health"])
    check("鉴权失败桶 health=auth", data["test2"]["health"] == "auth", data["test2"]["health"])
    check("能连不能下 health=probe_failed", data["test3"]["health"] == "probe_failed", data["test3"]["health"])
    check("broken 标记正确（只有坏的为 true）",
          [k for k, v in data.items() if v["broken"]] == ["test2", "test3"],
          [k for k, v in data.items() if v["broken"]])
    check("带中文标签", data["test2"]["health_label"] == "鉴权失败", data["test2"]["health_label"])
    check("带速度字段（供展示）", data["test"]["last_speed_kbps"] == 340, data["test"]["last_speed_kbps"])
    check("severity 可排序（鉴权失败最靠前）",
          data["test2"]["severity"] < data["test"]["severity"], "severity 顺序不对")

    # 4.4 ★ 自动停用（鉴权失败触发）→ 仍然标红、仍算故障（方案 B）
    #     停用是为了不再往里上传，但不该把「出事了」这件事藏起来
    set_bucket("test2", enabled=0)
    data = {b["label"]: b for b in c2.get("/api/buckets", headers=H).json()}
    check("★ 自动停用的桶 health 仍为 auth（标红）", data["test2"]["health"] == "auth",
          data["test2"]["health"])
    check("  仍算 broken（进顶部故障横幅）", data["test2"]["broken"] is True, data["test2"]["broken"])
    check("  标签仍是「鉴权失败」", data["test2"]["health_label"] == "鉴权失败",
          data["test2"]["health_label"])
    check("  原因说明它已被自动停用", "自动停用" in data["test2"]["health_reason"],
          data["test2"]["health_reason"])

    # 4.4b 连不上被自动停用 → 同样标红
    set_bucket("test3", enabled=0, last_health="unreachable", last_status="连接超时")
    data = {b["label"]: b for b in c2.get("/api/buckets", headers=H).json()}
    check("自动停用的连不上桶 → 仍标红 broken", data["test3"]["broken"] is True,
          (data["test3"]["health"], data["test3"]["broken"]))
    check("  health=unreachable", data["test3"]["health"] == "unreachable", data["test3"]["health"])

    # 4.4c 手动停用（没有故障记录）→ 灰色「已停用」，不算故障
    set_bucket("test", enabled=0, last_health="", last_status="ok")
    data = {b["label"]: b for b in c2.get("/api/buckets", headers=H).json()}
    check("手动停用 → health=disabled（灰色）", data["test"]["health"] == "disabled",
          data["test"]["health"])
    check("  手动停用不算 broken", data["test"]["broken"] is False, data["test"]["broken"])

    # 4.4d 通过 API 手动停用 → 自动清掉故障结论（否则手动关掉的桶会永远标红）
    set_bucket("test2", enabled=1, last_health="auth", last_status="403 AccessDenied")
    tid = [b for b in c2.get("/api/buckets", headers=H).json() if b["label"] == "test2"][0]["id"]
    payload = {"label": "test2", "bucket": "b2", "enabled": False, "path_style": True}
    rp = c2.put(f"/api/buckets/{tid}", json=payload, headers=H)
    check("PUT /api/buckets/{id} 停用 → 200", rp.status_code == 200, rp.text[:120])
    data = {b["label"]: b for b in c2.get("/api/buckets", headers=H).json()}
    check("★ API 手动停用后 → 变灰色 disabled", data["test2"]["health"] == "disabled",
          (data["test2"]["health"], data["test2"]["health_reason"]))
    check("  不再算 broken", data["test2"]["broken"] is False, data["test2"]["broken"])

    # 4.5 老数据兜底：没写过 last_health 也能推断出结论
    set_bucket("test3", enabled=1, last_health="", last_status="ok | 0KB/s · 首字节5ms ⚠️慢(<100)",
               last_speed_kbps=30)
    data = {b["label"]: b for b in c2.get("/api/buckets", headers=H).json()}
    check("老数据(speed=30, 无 last_health) → 推断为 slow", data["test3"]["health"] == "slow",
          data["test3"]["health"])

    set_bucket("test", enabled=1, last_health="", last_status="", last_checked="", last_speed_kbps=0)
    data = {b["label"]: b for b in c2.get("/api/buckets", headers=H).json()}
    check("从未巡检过的桶 → unknown", data["test"]["health"] == "unknown", data["test"]["health"])

    print()
    print("=" * 70)
    print("5) head_bucket 错误码回捞（HeadBucket 没有 body，得补一次 ListObjects 才认得出密钥错）")
    print("=" * 70)

    import s3util

    orig_mc = s3util.make_client

    class HeadFail:
        """只让 head_bucket 失败，list_objects_v2 按配置返回"""

        def __init__(self, head_exc, list_exc=None):
            self.head_exc = head_exc
            self.list_exc = list_exc
            self.calls = []

        def head_bucket(self, Bucket):
            self.calls.append("head")
            if isinstance(self.head_exc, Exception):
                raise self.head_exc
            return {}

        def list_objects_v2(self, Bucket, MaxKeys=1):
            self.calls.append("list")
            if self.list_exc:
                raise self.list_exc
            return {"Contents": []}

    def cerr(status, code):
        return ClientError(
            {"Error": {"Code": code, "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}},
            "Op",
        )

    # 5.1 正常
    okc = HeadFail(None)
    s3util.make_client = lambda r_: okc
    r = s3util.head_bucket({"bucket": "b", "label": "l"})
    check("head_bucket 成功 → ok=True", r["ok"] is True and r["message"] == "连接成功", r)

    # 5.2 ★ R2 上密钥错：HeadBucket 只给 400/Code="400"（无 body），补 ListObjects 拿真实错误码
    fc = HeadFail(cerr(400, "400"), cerr(403, "InvalidAccessKeyId"))
    s3util.make_client = lambda r_: fc
    r = s3util.head_bucket({"bucket": "b", "label": "l"})
    check("★ HeadBucket 400 无 body → 回捞真实错误码", "InvalidAccessKeyId" in r["message"], r["message"])
    check("  回捞确实走了 ListObjects", fc.calls == ["head", "list"], fc.calls)
    check("  main 判定为鉴权失败", main._is_auth_error(r["message"]) is True, r["message"])
    check("  老的 '400 400' 被判成非鉴权（这就是 bug 本身）",
          main._is_auth_error("400 400") is False, "400 400")

    # 5.3 head 失败但 list 能过 → 桶其实是通的，别误判
    lc = HeadFail(cerr(400, "400"), None)
    s3util.make_client = lambda r_: lc
    r = s3util.head_bucket({"bucket": "b", "label": "l"})
    check("head 失败但 list 通 → ok=True（不误判）", r["ok"] is True, r)

    # 5.4 明确的 AccessDenied 不做多余请求
    adc = HeadFail(cerr(403, "AccessDenied"))
    s3util.make_client = lambda r_: adc
    r = s3util.head_bucket({"bucket": "b", "label": "l"})
    check("403 AccessDenied → 不额外请求", adc.calls == ["head"], adc.calls)
    check("  直接判为鉴权失败", main._is_auth_error(r["message"]) is True, r["message"])

    # 5.5 网络层异常（非 ClientError）原样透出
    nc = HeadFail(ConnectionError("conn refused"))
    s3util.make_client = lambda r_: nc
    r = s3util.head_bucket({"bucket": "b", "label": "l"})
    check("连接异常 → ok=False 且带原因", r["ok"] is False and "conn refused" in r["message"], r)
    check("  不算鉴权失败", main._is_auth_error(r["message"]) is False, r["message"])

    # 5.6 桶不存在：回捞到 NoSuchBucket，不能算鉴权失败
    nbc = HeadFail(cerr(400, "400"), cerr(404, "NoSuchBucket"))
    s3util.make_client = lambda r_: nbc
    r = s3util.head_bucket({"bucket": "b", "label": "l"})
    check("桶不存在 → NoSuchBucket 透出", "NoSuchBucket" in r["message"], r["message"])
    check("  不算鉴权失败", main._is_auth_error(r["message"]) is False, r["message"])

    # 5.7 ★ R2 的另一种真实形态：错的 access key 给 400 InvalidArgument +
    #     "Credential access key has length 19, should be 32" —— 是凭证问题，不是连不上
    cred = ClientError(
        {"Error": {"Code": "InvalidArgument",
                   "Message": "Credential access key has length 19, should be 32"},
         "ResponseMetadata": {"HTTPStatusCode": 400}},
        "ListObjectsV2",
    )
    cc = HeadFail(cerr(400, "400"), cred)
    s3util.make_client = lambda r_: cc
    r = s3util.head_bucket({"bucket": "b", "label": "l"})
    check("★ 400 InvalidArgument + Credential 说明 → 判为鉴权失败",
          main._is_auth_error(r["message"]) is True, r["message"])
    check("  Message 被带出来（不然无从判断）", "should be 32" in r["message"], r["message"])

    # 5.8 真 key + 错 secret 的真实形态：403 SignatureDoesNotMatch
    check("403 SignatureDoesNotMatch 判为鉴权失败",
          main._is_auth_error("403 SignatureDoesNotMatch The request signature we calculated") is True)

    s3util.make_client = orig_mc

    print()
    print("=" * 70)
    print(f"结果: {len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        print("失败项:")
        for f in FAIL:
            print("  -", f)
    print("=" * 70)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main_test())
