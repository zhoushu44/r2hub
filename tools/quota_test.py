"""quota_test.py — verify R2 free-tier op counters and rotation skip. Local DB only, no CF calls."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["ADMIN_TOKEN"] = "t"
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["CHECK_INTERVAL_MIN"] = "0"
os.environ["MAX_CLASS_A_MONTH"] = "100"  # tiny limit for testing

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
import s3util  # noqa: E402
from s3util import op_count, op_counts_all, op_incr, op_over_limit  # noqa: E402

c = TestClient(main.app)
H = {"Authorization": "Bearer t"}


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL *** ") + name + ("" if cond else " " + str(extra)))


# counters increment
op_incr(1, "class_a", 5)
op_incr(1, "class_a", 3)
op_incr(1, "class_b", 7)
check("class_a counted 8", op_count(1, "class_a") == 8, op_count(1, "class_a"))
check("class_b counted 7", op_count(1, "class_b") == 7, op_count(1, "class_b"))
check("bucket 2 at 0", op_count(2, "class_a") == 0, op_count(2, "class_a"))
check("over_limit true at 100 cap after more", op_over_limit(1, "class_a") is False)
op_incr(1, "class_a", 92)
check("over_limit triggers at cap", op_over_limit(1, "class_a") is True, op_count(1, "class_a"))
check("counts_all shape", op_counts_all().get(1, {}).get("class_a") == 100, op_counts_all())

# rotation skips over-quota bucket: create 2 buckets, push bucket 1 over cap
r = c.post("/api/buckets", json={"label": "qa", "account_id": "", "access_key_id": "ak", "secret_access_key": "sk", "bucket": "ba"}, headers=H)
r = c.post("/api/buckets", json={"label": "qb", "account_id": "", "access_key_id": "ak", "secret_access_key": "sk", "bucket": "bb"}, headers=H)
# find real ids
ids = {b["label"]: b["id"] for b in c.get("/api/buckets", headers=H).json()}
qa, qb = ids["qa"], ids["qb"]
op_incr(qa, "class_a", 100)  # qa over cap
with main.db() as conn:
    cands = s3util.get_candidates(conn)  # auto mode
labels = [x["label"] for x in cands]
check("rotation skips over-quota qa", "qa" not in labels and labels == ["qb"], labels)

# explicit mode still returns the over-quota bucket (operator override)
with main.db() as conn:
    cands = s3util.get_candidates(conn, "qa")
check("explicit mode ignores quota", [x["label"] for x in cands] == ["qa"])

# bucket list exposes ops_month
ops = c.get("/api/buckets", headers=H).json()
row = next(x for x in ops if x["label"] == "qa")
check("ops_month exposed", row["ops_month"]["class_a"] >= 100, row["ops_month"])

print("DONE")
