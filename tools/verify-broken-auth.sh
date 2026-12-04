set -u
B="http://127.0.0.1:8133"
echo "==== 鉴权失败分级复测（两种真实形态都要判成「鉴权失败」） ===="
docker rm -f r2hub-t2 >/dev/null 2>&1
rm -rf /tmp/testdb2 && mkdir -p /tmp/testdb2
cp /opt/r2hub/data/r2hub.db /tmp/testdb2/r2hub.db
docker run -d --name r2hub-t2 -p 8133:8100 -v /tmp/testdb2:/data --env-file /opt/r2hub/r2hub.env zhoushu1/r2hub:1.3 >/dev/null
for i in $(seq 1 20); do curl -s --max-time 2 "$B/health" >/dev/null 2>&1 && break; sleep 1; done
echo "  临时实例: $(curl -s --max-time 3 "$B/health")"

# 两个坏桶，配置完全照抄真实桶，只动密钥：
#   zz-badsecret = 真 access_key + 错 secret  → R2 应回 403 SignatureDoesNotMatch
#   zz-badkey    = 长度不对的假 access_key   → R2 应回 400 InvalidArgument + Credential...
docker exec r2hub-t2 python -c '
import sqlite3, json
c = sqlite3.connect("/data/r2hub.db"); c.row_factory = sqlite3.Row
row = dict(c.execute("SELECT * FROM buckets ORDER BY id LIMIT 1").fetchone())
base = {"account_id": row["account_id"], "bucket": row["bucket"],
        "endpoint": row["endpoint"] or "", "public_base_url": "",
        "path_style": int(row["path_style"] or 0), "enabled": 1,
        "check_interval_min": 0, "expire_days": 0}
a = dict(base, label="zz-badsecret", access_key_id=row["access_key_id"],
         secret_access_key="wrongsecretwrongsecret")
b = dict(base, label="zz-badkey", access_key_id="AKIAWRONGWRONGWRONG",
         secret_access_key="wrongsecretwrongsecret")
open("/tmp/pa.json", "w").write(json.dumps(a))
open("/tmp/pb.json", "w").write(json.dumps(b))
print("  真实桶: %s / %s / path_style=%s" % (row["account_id"], row["bucket"], row["path_style"]))
'
docker cp r2hub-t2:/tmp/pa.json /tmp/pa.json >/dev/null 2>&1
docker cp r2hub-t2:/tmp/pb.json /tmp/pb.json >/dev/null 2>&1
TOK=$(grep '^ADMIN_TOKEN=' /opt/r2hub/r2hub.env | cut -d= -f2-)
H="Authorization: Bearer $TOK"
echo "  A 真key错secret: $(curl -s --max-time 15 -X POST -H "$H" -H 'Content-Type: application/json' "$B/api/buckets" -d @/tmp/pa.json)"
echo "  B 假key:         $(curl -s --max-time 15 -X POST -H "$H" -H 'Content-Type: application/json' "$B/api/buckets" -d @/tmp/pb.json)"

curl -s --max-time 240 -X POST -H "$H" "$B/api/buckets/check_all" -o /dev/null -w "  check_all HTTP=%{http_code}\n"
curl -s --max-time 15 -H "$H" "$B/api/buckets" -o /tmp/tc.json
docker cp /tmp/tc.json r2hub-t2:/tmp/tc.json >/dev/null 2>&1
docker exec r2hub-t2 python -c '
import json
rows = {b["label"]: b for b in json.load(open("/tmp/tc.json"))}
print()
print("  %-14s %-13s %-10s %-7s %s" % ("bucket", "health", "标签", "broken", "原因"))
for k in ("zz-badsecret", "zz-badkey"):
    b = rows[k]
    print("  %-14s %-13s %-10s %-7s %s" % (k, b["health"], b["health_label"], b["broken"],
          (b["health_reason"] or b["last_status"] or "")[:64]))
print()
for k in ("zz-badsecret", "zz-badkey"):
    b = rows[k]
    assert b["health"] == "auth", "%s 期望 auth，实际 %s（%s）" % (k, b["health"], b["last_status"])
    assert b["health_label"] == "鉴权失败", b["health_label"]
    assert b["broken"] is True, "%s 应计为故障" % k
for k in rows:
    if k.startswith("acct"):
        assert rows[k]["broken"] is False, "正常桶 %s 被误标" % k
print("  ✅ 两种密钥错都判成「鉴权失败」，正常桶没被误标")
'
echo "==== 清理 ===="
docker rm -f r2hub-t2 >/dev/null 2>&1 && echo "  临时容器已删"
rm -rf /tmp/testdb2 /tmp/tc.json /tmp/pa.json /tmp/pb.json
docker ps --filter name=^r2hub$ --format '  生产实例: {{.Names}}  {{.Status}}'
