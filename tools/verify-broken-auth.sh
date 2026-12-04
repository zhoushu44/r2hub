set -u
B="http://127.0.0.1:8133"
echo "==== 补测：鉴权失败（密钥错）应显示「鉴权失败」，不能混成「连不上」 ===="
docker rm -f r2hub-t2 >/dev/null 2>&1
rm -rf /tmp/testdb2 && mkdir -p /tmp/testdb2
cp /opt/r2hub/data/r2hub.db /tmp/testdb2/r2hub.db
docker run -d --name r2hub-t2 -p 8133:8100 -v /tmp/testdb2:/data --env-file /opt/r2hub/r2hub.env zhoushu1/r2hub:1.3 >/dev/null
for i in $(seq 1 20); do curl -s --max-time 2 "$B/health" >/dev/null 2>&1 && break; sleep 1; done
echo "  临时实例: $(curl -s --max-time 3 "$B/health")"

# 真实桶的 endpoint 列是空的：R2 默认用 account_id 拼 https://<acct>.r2.cloudflarestorage.com
# 所以取真实 account_id + 真实桶名，只把密钥换错，让请求真的到得了 R2 并被 403 拒掉
INFO=$(docker exec r2hub-t2 python -c 'import sqlite3;c=sqlite3.connect("/data/r2hub.db");r=c.execute("SELECT account_id, bucket FROM buckets ORDER BY id LIMIT 1").fetchone();print("%s|%s" % (r[0], r[1]))')
ACCT=$(echo "$INFO" | cut -d'|' -f1)
BKT=$(echo "$INFO" | cut -d'|' -f2)
echo "  真实 account_id=$ACCT  真实桶名=$BKT   （只换密钥）"
if [ -z "$ACCT" ]; then echo "  ⚠️ 取不到 account_id，跳过"; docker rm -f r2hub-t2 >/dev/null; exit 1; fi

TOK=$(grep '^ADMIN_TOKEN=' /opt/r2hub/r2hub.env | cut -d= -f2-)
H="Authorization: Bearer $TOK"

PAYLOAD=$(printf '{"label":"zz-badkey","account_id":"%s","access_key_id":"AKIAWRONGWRONGWRONG","secret_access_key":"wrongsecretwrongsecret","bucket":"%s","endpoint":"","public_base_url":"","path_style":0,"enabled":1,"check_interval_min":0,"expire_days":0}' "$ACCT" "$BKT")
echo "  建桶: $(curl -s --max-time 15 -X POST -H "$H" -H 'Content-Type: application/json' "$B/api/buckets" -d "$PAYLOAD")"

curl -s --max-time 240 -X POST -H "$H" "$B/api/buckets/check_all" -o /dev/null -w "  check_all HTTP=%{http_code}\n"

curl -s --max-time 15 -H "$H" "$B/api/buckets" -o /tmp/tc.json
docker cp /tmp/tc.json r2hub-t2:/tmp/tc.json >/dev/null 2>&1
docker exec r2hub-t2 python -c '
import json
rows = {b["label"]: b for b in json.load(open("/tmp/tc.json"))}
b = rows["zz-badkey"]
print("  zz-badkey -> health=%s 标签=%s broken=%s" % (b["health"], b["health_label"], b["broken"]))
print("  原因: %s" % ((b["health_reason"] or b["last_status"] or "")[:120]))
assert b["health"] == "auth", "期望 auth，实际 %s" % b["health"]
assert b["broken"] is True, "鉴权失败应算故障"
assert b["health_label"] == "鉴权失败", b["health_label"]
print("  ✅ 密钥错被判成「鉴权失败」并计为故障，与「连不上」区分开了")
'

echo "==== 清理 ===="
docker rm -f r2hub-t2 >/dev/null 2>&1 && echo "  临时容器已删"
rm -rf /tmp/testdb2 /tmp/tc.json
docker ps --filter name=^r2hub$ --format '  生产实例: {{.Names}}  {{.Status}}'
