set -u
B="http://127.0.0.1:8100"
TOK=$(grep '^ADMIN_TOKEN=' /opt/r2hub/r2hub.env | cut -d= -f2-)
H="Authorization: Bearer $TOK"
TMP=/tmp/r2h-up
rm -rf $TMP && mkdir -p $TMP

# 1x1 PNG
python3 - <<'PY'
import base64, pathlib
pathlib.Path("/tmp/r2h-up/t.png").write_bytes(base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="))
PY
echo "  测试图大小: $(stat -c%s $TMP/t.png) B"

echo "==== 11) 走真实上传链路（验证新对象也带 immutable 缓存头） ===="
UP=$(curl -s --max-time 60 -X POST -H "$H" "$B/upload" -F "file=@$TMP/t.png;type=image/png")
echo "  响应: $(echo "$UP" | head -c 300)"
KEY=$(echo "$UP" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("key") or d.get("data",{}).get("key",""))' 2>/dev/null)
ID=$(echo "$UP" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("id") or d.get("data",{}).get("id",""))' 2>/dev/null)
LABEL=$(echo "$UP" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("bucket") or d.get("data",{}).get("bucket",""))' 2>/dev/null)
echo "  key=$KEY id=$ID bucket=$LABEL"

if [ -n "$KEY" ]; then
  echo "  ---- 新对象 /f/ 响应头 ----"
  curl -s -o /dev/null -D - --max-time 20 "$B/f/$LABEL/$KEY" | grep -Ei '^HTTP/|^cache-control|^accept-ranges|^content-length' | sed 's/^/    /'
  echo "  ---- 新对象 Range 0-0 ----"
  curl -s -o /dev/null -D - -H 'Range: bytes=0-0' --max-time 20 "$B/f/$LABEL/$KEY" | grep -Ei '^HTTP/|^content-range' | sed 's/^/    /'
  echo "  ---- 清理测试对象 ----"
  curl -s --max-time 30 -X DELETE -H "$H" "$B/api/images/$ID" -o /dev/null -w "    DELETE HTTP=%{http_code}\n"
fi

echo
echo "==== 12) 失效记录体检（记录在 / 对象不在） ===="
curl -s --max-time 15 -H "$H" "$B/api/buckets" -o $TMP/b.json
docker cp $TMP/b.json r2hub:/tmp/b.json >/dev/null 2>&1
docker exec r2hub python -c '
import json
for b in json.load(open("/tmp/b.json")):
    print("   -", b["label"], "| health=", b["health"], "| 记录数=", b["platform_count"],
          "| 速度=", round(b["last_speed_kbps"],1), "KB/s")
'
rm -rf $TMP
echo
echo "==== 13) 回滚容器清单（确认无误后可删） ===="
docker ps -a --filter "name=r2hub-before-" --format '  {{.Names}}  {{.Status}}'
docker image ls zhoushu1/r2hub --format '  镜像 {{.Tag}}  {{.Size}}  创建于 {{.CreatedSince}}'
