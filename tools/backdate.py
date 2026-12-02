import datetime
import sys

sys.path.insert(0, "/app")
from db import db

with db() as c:
    old = (datetime.datetime.now() - datetime.timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("UPDATE images SET created_at=? WHERE size=70", (old,))
    print("backdated rows:", c.execute("SELECT COUNT(*) n FROM images WHERE size=70").fetchone()["n"])
