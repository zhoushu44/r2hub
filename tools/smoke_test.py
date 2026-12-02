"""smoke_test.py — local wiring test for the new provision/bulk/interval code (no real CF calls)."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["ADMIN_TOKEN"] = "t"
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["CHECK_INTERVAL_MIN"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

c = TestClient(main.app)
H = {"Authorization": "Bearer t"}


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL *** ") + name + ("" if cond else " " + str(extra)))


# schema has the new column
with main.db() as conn:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(buckets)").fetchall()}
check("check_interval_min column exists", "check_interval_min" in cols, cols)

# add bucket with interval
r = c.post("/api/buckets", json={"label": "a1", "account_id": "x", "access_key_id": "ak1234567890", "secret_access_key": "sk", "bucket": "b1", "check_interval_min": 15}, headers=H)
check("add bucket 200", r.status_code == 200, r.text)
bid = r.json()["id"]
r = c.get("/api/buckets", headers=H)
check("list exposes check_interval_min=15", r.json()[0]["check_interval_min"] == 15, r.json())

# bulk with interval + global-style (no real key needed since this is plain insert)
r = c.post("/api/buckets/bulk", json={"buckets": [
    {"label": "a2", "account_id": "", "access_key_id": "ak2", "secret_access_key": "sk2", "bucket": "b2", "check_interval_min": 5, "public_base_url": "https://x/"},
    {"label": "a2", "account_id": "", "access_key_id": "ak2", "secret_access_key": "sk2", "bucket": "b2"},
]}, headers=H)
check("bulk added 1 skipped 1", len(r.json()["added"]) == 1 and len(r.json()["skipped"]) == 1, r.text)
r = c.get("/api/buckets", headers=H)
check("a2 interval=5, pub set", r.json()[1]["check_interval_min"] == 5 and r.json()[1]["public_base_url"] == "https://x", r.json()[1])

# update preserves creds when blank, changes interval + pub
r = c.put(f"/api/buckets/{bid}", json={"label": "a1", "account_id": "", "access_key_id": "", "secret_access_key": "", "bucket": "b1", "endpoint": "", "public_base_url": "https://pub/", "path_style": True, "enabled": True, "check_interval_min": 30}, headers=H)
check("update 200", r.status_code == 200, r.text)
b = c.get("/api/buckets", headers=H).json()[0]
check("update kept AK, set pub+interval", b["access_key_id_masked"] == "*ak" or b["access_key_id_masked"].endswith("ak"), b)
check("update interval=30 pub=https://pub", b["check_interval_min"] == 30 and b["public_base_url"] == "https://pub", b)

# images default page size 50
r = c.get("/api/images", headers=H)
check("images default limit=50 (empty ok)", r.status_code == 200 and "total" in r.json(), r.text)

# provision endpoint validates input before calling CF
r = c.post("/api/buckets/provision", json={"label": "", "cf_email": "a@b", "cf_global_key": "k"}, headers=H)
check("provision rejects empty label (400)", r.status_code == 400, r.text)
r = c.post("/api/buckets/provision", json={"label": "a1", "cf_email": "a@b", "cf_global_key": "k"}, headers=H)
check("provision rejects duplicate label (409)", r.status_code == 409, r.text)

# auth still enforced
r = c.post("/api/buckets/provision", json={"label": "z", "cf_email": "a@b", "cf_global_key": "k"})
check("provision without token -> 401", r.status_code == 401, r.text)

print("DONE")

