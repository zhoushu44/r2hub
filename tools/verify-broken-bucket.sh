set -u
B="http://127.0.0.1:8132"
IMG=$(docker inspect r2hub --format '{{.Config.Image}}')
echo "==== 用生产库副本起一个临时实例（8132），验证「真坏桶能不能显示出来」（镜像 $IMG） ===="
docker rm -f r2hub-t1 >/dev/null 2>&1
rm -rf /tmp/testdb && mkdir -p /tmp/testdb
cp /opt/r2hub/data/r2hub.db /tmp/testdb/r2hub.db
echo "  库副本: $(stat -c%s /tmp/testdb/r2hub.db) B"

docker run -d --name r2hub-t1 -p 8132:8100 -v /tmp/testdb:/data --env-file /opt/r2hub/r2hub.env "$IMG" >/dev/null
for i in $(seq 1 20); do
  curl -s --max-time 2 "$B/health" >/dev/null 2>&1 && break
  sleep 1
done
echo "  临时实例: $(curl -s --max-time 3 "$B/health")"

TOK=$(grep '^ADMIN_TOKEN=' /opt/r2hub/r2hub.env | cut -d= -f2-)
H="Authorization: Bearer $TOK"

EP=$(docker exec r2hub-t1 python -c '
import sqlite3
c = sqlite3.connect("/data/r2hub.db")
print(c.execute("SELECT endpoint FROM buckets WHERE endpoint<>\"\" LIMIT 1").fetchone()[0])')
echo "  拿一个真实 endpoint 做鉴权测试: $EP"

mk() {
  curl -s --max-time 15 -X POST -H "$H" -H 'Content-Type: application/json' "$B/api/buckets" -d "$1"
}

echo
echo "==== A) 造两个坏桶 ===="
echo "  A1 密钥错(鉴权失败): $(mk "{\"label\":\"zz-badkey\",\"account_id\":\"zz\",\"access_key_id\":\"AKIAWRONGWRONGWRONG\",\"secret_access_key\":\"wrongsecretwrongsecret\",\"bucket\":\"does-not-exist\",\"endpoint\":\"$EP\",\"public_base_url\":\"\",\"path_style\":0,\"enabled\":1,\"check_interval_min\":0,\"expire_days\":0}")"
echo "  A2 端点不通(连不上): $(mk '{"label":"zz-dead","account_id":"zz","access_key_id":"AKIADEAD","secret_access_key":"deadsecret","bucket":"nope","endpoint":"https://127.0.0.1:1","public_base_url":"","path_style":1,"enabled":1,"check_interval_min":0,"expire_days":0}')"

echo
echo "==== B) 跑一次巡检，看坏桶有没有被挑出来 ===="
curl -s --max-time 180 -X POST -H "$H" "$B/api/buckets/check_all" -o /dev/null -w "  check_all HTTP=%{http_code}\n"

curl -s --max-time 15 -H "$H" "$B/api/buckets" -o /tmp/tb.json
docker cp /tmp/tb.json r2hub-t1:/tmp/tb.json >/dev/null 2>&1
docker exec r2hub-t1 python -c '
import json
rows = json.load(open("/tmp/tb.json"))
print("  桶数:", len(rows))
print("  %-22s %-13s %-8s %-6s %s" % ("label","health","标签","broken","状态"))
for b in rows:
    print("  %-22s %-13s %-8s %-6s %s" % (
        b["label"], b["health"], b["health_label"], b["broken"], (b["health_reason"] or "")[:52]))
broken = [b["label"] for b in rows if b["broken"]]
print("  ==> broken 列表:", broken if broken else "（空）")
assert "zz-badkey" in broken, "密钥错的桶没被标成故障！"
assert "zz-dead" in broken, "端点不通的桶没被标成故障！"
assert all(not b["broken"] for b in rows if b["label"].startswith("acct")), "正常桶被误标了！"
print("  ✅ 两个坏桶都显示为 broken，两个正常桶都没被误标")
'

echo
echo "==== C) 停用的桶应该显示「已停用」而不是故障 ===="
BID=$(docker exec r2hub-t1 python -c '
import sqlite3
c = sqlite3.connect("/data/r2hub.db")
print(c.execute("SELECT id FROM buckets WHERE label=\"zz-dead\"").fetchone()[0])')
curl -s --max-time 15 -X POST -H "$H" -H 'Content-Type: application/json' "$B/api/buckets/$BID/toggle" -o /dev/null -w "  toggle HTTP=%{http_code}\n" 2>/dev/null
docker exec r2hub-t1 python -c '
import sqlite3
c = sqlite3.connect("/data/r2hub.db")
c.execute("UPDATE buckets SET enabled=0 WHERE label=\"zz-dead\""); c.commit()
print("  已置 enabled=0")'
curl -s --max-time 180 -X POST -H "$H" "$B/api/buckets/check_all" -o /dev/null
curl -s --max-time 15 -H "$H" "$B/api/buckets" -o /tmp/tb2.json
docker cp /tmp/tb2.json r2hub-t1:/tmp/tb2.json >/dev/null 2>&1
docker exec r2hub-t1 python -c '
import json
rows = {b["label"]: b for b in json.load(open("/tmp/tb2.json"))}
d = rows["zz-dead"]
print("  zz-dead -> health=%s 标签=%s broken=%s 原因=%s" % (d["health"], d["health_label"], d["broken"], d["health_reason"]))
assert d["health"] == "disabled", "停用的桶没被判成 disabled"
assert d["broken"] is False, "停用不该算故障"
print("  ✅ 停用优先于故障，不误报")
'

echo
echo "==== D) 前端页面确实带了健康列与故障横幅 ===="
docker exec r2hub-t1 sh -c 'grep -c "bucketAlerts" /app/static/index.html; grep -o "健康</th>" /app/static/index.html | head -1'

echo
echo "==== 清理临时实例 ===="
docker rm -f r2hub-t1 >/dev/null 2>&1 && echo "  临时容器已删"
rm -rf /tmp/testdb /tmp/tb.json /tmp/tb2.json
echo "==== 生产实例未受影响 ===="
docker ps --filter name=^r2hub$ --format '  {{.Names}}  {{.Status}}'
curl -s --max-time 5 http://127.0.0.1:8100/health; echo
