#!/usr/bin/env python3
"""
验证 PostgreSQL 分支的列级迁移（生产用 PG，本地无 Docker/PG 可起，
所以用「假 PG 连接池」验证代码逻辑与 SQL 文本）。

重点：CREATE TABLE IF NOT EXISTS 不会给已存在的老表补列，
生产 PG 从 v1.2 升到 v1.3 必须靠 ALTER ... ADD COLUMN IF NOT EXISTS。

    python tools/test_pg_migration.py
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("ADMIN_TOKEN", "t")
os.environ.setdefault("DB_PATH", os.path.join(ROOT, "data", "_pgtest.db"))
sys.path.insert(0, ROOT)

import db  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  {extra}"))


# ---------------- 假 PG ----------------
class FakeCursor:
    def __init__(self, store, log):
        self.store = store
        self.log = log

    def execute(self, sql, params=()):
        self.log.append(sql.strip())
        s = " ".join(sql.split())

        m = re.match(r"^CREATE TABLE IF NOT EXISTS (\w+)", s, re.I)
        if m:
            t = m.group(1)
            if t in self.store:
                raise Exception(f'relation "{t}" already exists')
            self.store[t] = set()
            # 从 DDL 里粗略抽列名
            for line in sql.splitlines():
                mm = re.match(r"\s*(\w+)\s+(BIGINT|INTEGER|TEXT|DOUBLE|BOOLEAN|REAL)", line)
                if mm:
                    self.store[t].add(mm.group(1))
            return self

        m = re.match(r"^ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)\s+(.+)$", s, re.I)
        if m:
            t, col, ddl = m.group(1), m.group(2), m.group(3)
            if t not in self.store:
                raise Exception(f'relation "{t}" does not exist')
            self.store[t].add(col)  # IF NOT EXISTS 语义：已存在就跳过
            return self

        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def commit(self):
        pass


class FakeConnCtx:
    def __init__(self, store, log):
        self.store = store
        self.log = log
        self.cur = FakeCursor(store, log)

    def __enter__(self):
        return self.cur

    def __exit__(self, *a):
        return False

    def commit(self):
        pass


class FakePool:
    def __init__(self, store, log):
        self.store = store
        self.log = log

    def connection(self):
        return FakeConnCtx(self.store, self.log)


def main():
    print("=" * 70)
    print("PostgreSQL 分支：老库列级迁移")
    print("=" * 70)

    # 模拟一个已经在跑 v1.2 的生产库：buckets 只有老列
    old_cols = {
        "id", "label", "account_id", "access_key_id", "secret_access_key", "bucket",
        "endpoint", "public_base_url", "path_style", "enabled",
        "failed_count", "last_checked", "last_status", "created_at",
    }
    store = {"buckets": set(old_cols)}
    log = []

    db.IS_PG = True
    db._pg = lambda: FakePool(store, log)   # ★ 替换连接池

    print(f"  迁移前 buckets 列数: {len(store['buckets'])}")

    db.init_db()

    after = store["buckets"]
    print(f"  迁移后 buckets 列数: {len(after)}")
    new_cols = sorted(after - old_cols)
    print(f"  新增列: {new_cols}")

    check("补上 last_speed_kbps", "last_speed_kbps" in after)
    check("补上 last_ttfb_ms", "last_ttfb_ms" in after)
    check("补上 last_health", "last_health" in after)
    check("同时补齐历史遗留列 check_interval_min", "check_interval_min" in after)
    check("同时补齐历史遗留列 expire_days", "expire_days" in after)
    check("原有列没被破坏", old_cols <= after, old_cols - after)

    alters = [s for s in log if s.upper().startswith("ALTER TABLE")]
    print(f"  发出的 ALTER 语句: {len(alters)} 条")
    check("全部 ALTER 都带 IF NOT EXISTS（幂等）",
          alters and all("IF NOT EXISTS" in a.upper() for a in alters),
          alters[:3])
    check("ALTER 只针对 buckets 表",
          all(a.split()[2] == "buckets" for a in alters), alters[:3])

    # 幂等：再跑一次不应报错、列集合不变
    log2 = []
    db._pg = lambda: FakePool(store, log2)
    before2 = set(store["buckets"])
    try:
        db.init_db()
        again_ok = True
        err = ""
    except Exception as e:
        again_ok = False
        err = repr(e)
    check("重复执行 init_db 不报错（可安全重启）", again_ok, err)
    check("重复执行后列集合不变", store["buckets"] == before2)

    # 全新库：CREATE 先跑，ALTER 后跑，不应报错
    fresh = {}
    log3 = []
    db._pg = lambda: FakePool(fresh, log3)
    try:
        db.init_db()
        fresh_ok = True
        err3 = ""
    except Exception as e:
        fresh_ok = False
        err3 = repr(e)
    check("全新 PG 库首次初始化不报错", fresh_ok, err3)
    check("全新库也建出了 buckets 表", "buckets" in fresh, list(fresh))

    print()
    print("=" * 70)
    print(f"结果: {len(PASS)} 通过 / {len(FAIL)} 失败")
    for f in FAIL:
        print("  -", f)
    print("=" * 70)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
