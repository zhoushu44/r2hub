import os
import random
import sqlite3
import time
from contextlib import contextmanager

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "data", "r2hub.db"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://"))

_pg_pool = None


def _pg():
    global _pg_pool
    if _pg_pool is None:
        from psycopg_pool import ConnectionPool

        max_size = int(os.environ.get("PG_POOL_MAX", "25"))
        _pg_pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=max_size, open=True,
                                  kwargs={"autocommit": False})
    return _pg_pool


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _PgConn:
    def __init__(self, conn):
        self._c = conn

    def execute(self, sql, params=()):
        cur = self._c.execute(sql.replace("?", "%s"), tuple(params))
        if cur.description:
            cols = [d.name for d in cur.description]
            return _Cursor([dict(zip(cols, row)) for row in cur.fetchall()])
        return _Cursor([])

    def commit(self):
        pass


class _SqliteConn:
    RETRIES = int(os.environ.get("SQLITE_LOCK_RETRIES", "60"))

    def __init__(self, conn):
        self._c = conn

    def execute(self, sql, params=()):
        delay = 0.03
        last = None
        for attempt in range(self.RETRIES):
            try:
                return self._c.execute(sql, tuple(params))
            except sqlite3.OperationalError as e:
                msg = str(e).lower()
                if ("locked" in msg or "busy" in msg) and attempt < self.RETRIES - 1:
                    last = e
                    time.sleep(delay + random.random() * delay)
                    delay = min(delay * 1.7, 0.6)
                    continue
                raise
        raise last

    def commit(self):
        self._c.commit()


def _connect_sqlite() -> sqlite3.Connection:
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db():
    if IS_PG:
        with _pg().connection() as c:
            yield _PgConn(c)
    else:
        conn = _connect_sqlite()
        try:
            yield _SqliteConn(conn)
            conn.commit()
        finally:
            conn.close()


SQLITE_SCHEMA = """CREATE TABLE IF NOT EXISTS buckets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT UNIQUE NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    access_key_id TEXT NOT NULL,
    secret_access_key TEXT NOT NULL,
    bucket TEXT NOT NULL,
    endpoint TEXT NOT NULL DEFAULT '',
    public_base_url TEXT NOT NULL DEFAULT '',
    path_style INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    failed_count INTEGER NOT NULL DEFAULT 0,
    last_checked TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '',
    last_speed_kbps REAL NOT NULL DEFAULT 0,
    last_ttfb_ms INTEGER NOT NULL DEFAULT 0,
    last_health TEXT NOT NULL DEFAULT '',
    check_interval_min INTEGER NOT NULL DEFAULT 0,
    expire_days INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket_id INTEGER NOT NULL REFERENCES buckets(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    content_type TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_images_bucket ON images(bucket_id, id DESC);
CREATE TABLE IF NOT EXISTS cloudflare_credentials (
    account_ref TEXT PRIMARY KEY,
    account_id_cipher TEXT NOT NULL,
    email_cipher TEXT NOT NULL,
    global_api_key_cipher TEXT,
    api_token_cipher TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS dns_credentials (
    name_ref TEXT PRIMARY KEY,
    name_cipher TEXT NOT NULL,
    api_key_cipher TEXT NOT NULL,
    api_secret_cipher TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS op_counters (
    bucket_id INTEGER NOT NULL,
    month TEXT NOT NULL,
    class_a INTEGER NOT NULL DEFAULT 0,
    class_b INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_id, month)
);
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT UNIQUE NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_used_at TEXT NOT NULL DEFAULT ''
);
"""

PG_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS buckets (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        label TEXT UNIQUE NOT NULL,
        account_id TEXT NOT NULL DEFAULT '',
        access_key_id TEXT NOT NULL,
        secret_access_key TEXT NOT NULL,
        bucket TEXT NOT NULL,
        endpoint TEXT NOT NULL DEFAULT '',
        public_base_url TEXT NOT NULL DEFAULT '',
        path_style INTEGER NOT NULL DEFAULT 1,
        enabled INTEGER NOT NULL DEFAULT 1,
        failed_count INTEGER NOT NULL DEFAULT 0,
        last_checked TEXT NOT NULL DEFAULT '',
        last_status TEXT NOT NULL DEFAULT '',
        last_speed_kbps DOUBLE PRECISION NOT NULL DEFAULT 0,
        last_ttfb_ms INTEGER NOT NULL DEFAULT 0,
        last_health TEXT NOT NULL DEFAULT '',
        check_interval_min INTEGER NOT NULL DEFAULT 0,
        expire_days INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT (now()::text)
    )""",
    """CREATE TABLE IF NOT EXISTS images (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        bucket_id BIGINT NOT NULL REFERENCES buckets(id) ON DELETE CASCADE,
        key TEXT NOT NULL,
        filename TEXT NOT NULL DEFAULT '',
        size BIGINT NOT NULL DEFAULT 0,
        content_type TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (now()::text)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_images_bucket ON images(bucket_id, id DESC)",
    """CREATE TABLE IF NOT EXISTS cloudflare_credentials (
        account_ref TEXT PRIMARY KEY,
        account_id_cipher TEXT NOT NULL,
        email_cipher TEXT NOT NULL,
        global_api_key_cipher TEXT,
        api_token_cipher TEXT,
        created_at TEXT NOT NULL DEFAULT (now()::text),
        updated_at TEXT NOT NULL DEFAULT (now()::text)
    )""",
    """CREATE TABLE IF NOT EXISTS dns_credentials (
        name_ref TEXT PRIMARY KEY,
        name_cipher TEXT NOT NULL,
        api_key_cipher TEXT NOT NULL,
        api_secret_cipher TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (now()::text),
        updated_at TEXT NOT NULL DEFAULT (now()::text)
    )""",
    "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS op_counters (
        bucket_id BIGINT NOT NULL,
        month TEXT NOT NULL,
        class_a BIGINT NOT NULL DEFAULT 0,
        class_b BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (bucket_id, month)
    )""",
    """CREATE TABLE IF NOT EXISTS api_keys (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL,
        key_prefix TEXT NOT NULL,
        key_hash TEXT UNIQUE NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT (now()::text),
        last_used_at TEXT NOT NULL DEFAULT ''
    )""",
]

# 与 SQLite 分支等价的列级迁移：CREATE TABLE IF NOT EXISTS 不会给已存在的老表补列，
# 升级到 v1.3 的 PG 实例必须靠这里补 last_speed_kbps / last_ttfb_ms / last_health。
# 幂等：ADD COLUMN IF NOT EXISTS。
PG_MIGRATIONS = [
    ("buckets", "failed_count", "INTEGER NOT NULL DEFAULT 0"),
    ("buckets", "last_checked", "TEXT NOT NULL DEFAULT ''"),
    ("buckets", "last_status", "TEXT NOT NULL DEFAULT ''"),
    ("buckets", "last_speed_kbps", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
    ("buckets", "last_ttfb_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("buckets", "last_health", "TEXT NOT NULL DEFAULT ''"),
    ("buckets", "check_interval_min", "INTEGER NOT NULL DEFAULT 0"),
    ("buckets", "expire_days", "INTEGER NOT NULL DEFAULT 0"),
]


def get_meta(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    if row is None:
        return default
    return row["v"] if isinstance(row, dict) else row[0]


def set_meta(conn, key: str, value: str):
    conn.execute(
        "INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, value),
    )


def init_db():
    if IS_PG:
        import time as _t

        for stmt in PG_SCHEMA:
            for attempt in range(20):
                try:
                    with _pg().connection() as c:
                        c.execute(stmt)
                        c.commit()
                    break
                except Exception as e:
                    if "already exists" in str(e):
                        break
                    _t.sleep(0.5)
        # CREATE TABLE IF NOT EXISTS 不会给「已存在的老表」加列，
        # 这里补上与 SQLite 分支等价的列级迁移（PG 9.6+ 支持 ADD COLUMN IF NOT EXISTS）
        for attempt in range(20):
            try:
                with _pg().connection() as c:
                    for table, col, ddl in PG_MIGRATIONS:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
                    c.commit()
                break
            except Exception as e:
                if attempt == 19:
                    raise
                _t.sleep(0.5)
        return
    conn = _connect_sqlite()
    try:
        conn.executescript(SQLITE_SCHEMA)
        conn.commit()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(buckets)").fetchall()}
        if "failed_count" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN failed_count INTEGER NOT NULL DEFAULT 0")
        if "last_checked" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN last_checked TEXT NOT NULL DEFAULT ''")
        if "last_status" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN last_status TEXT NOT NULL DEFAULT ''")
        if "last_speed_kbps" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN last_speed_kbps REAL NOT NULL DEFAULT 0")
        if "last_ttfb_ms" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN last_ttfb_ms INTEGER NOT NULL DEFAULT 0")
        if "last_health" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN last_health TEXT NOT NULL DEFAULT ''")
        if "check_interval_min" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN check_interval_min INTEGER NOT NULL DEFAULT 0")
        if "expire_days" not in cols:
            conn.execute("ALTER TABLE buckets ADD COLUMN expire_days INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    finally:
        conn.close()


def insert_returning_id(conn, sql: str, params: tuple) -> int:
    sql = sql.strip().rstrip(";")
    if IS_PG:
        cur = conn.execute(sql + " RETURNING id", params)
        return int(cur.fetchone()["id"])
    cur = conn.execute(sql, params)
    return cur.lastrowid
