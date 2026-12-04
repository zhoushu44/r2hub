set -u
STAMP=$(date +%Y%m%d-%H%M%S)
cd /opt/r2hub || exit 1
OLD_NAME="r2hub-before-$STAMP"
NEW_UP=0

rollback() {
  echo "❌ $1"
  echo "---- 新容器日志 ----"
  docker logs --tail=40 r2hub 2>&1 || true
  docker rm -f r2hub >/dev/null 2>&1 || true
  if docker ps -a --format '{{.Names}}' | grep -qx "$OLD_NAME"; then
    docker rename "$OLD_NAME" r2hub && docker start r2hub >/dev/null
    sleep 6
    echo "回滚后 /health: $(curl -s --max-time 5 http://127.0.0.1:8100/health)"
  else
    echo "⚠️ 找不到旧容器 $OLD_NAME，请人工介入"
  fi
  exit 1
}

echo "==== 0) 升级前状态 ===="
curl -s --max-time 5 http://127.0.0.1:8100/health; echo
docker inspect r2hub --format '  当前镜像: {{.Config.Image}}  启动于: {{.State.StartedAt}}'

echo "==== 1) 备份 SQLite 数据库 ===="
cp data/r2hub.db "data/r2hub.db.bak-before-1.3-$STAMP" && echo "  ✅ data/r2hub.db.bak-before-1.3-$STAMP"

echo "==== 2) 固化现有环境变量到 r2hub.env (600) ===="
umask 077
docker inspect r2hub --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | grep -E '^(ADMIN_TOKEN|WORKERS|THREADPOOL_TOKENS|CHECK_INTERVAL_MIN|PUBLIC_BASE|PORT|DB_PATH|UVICORN_HOST|CF_CREDENTIALS_KEY|MAX_UPLOAD_MB|MAX_BUCKET_GB|UNHEALTHY_FAILS|MAX_CLASS_A_MONTH|MAX_CLASS_B_MONTH|SMART_UPLOAD|SMART_THRESHOLD_MB|LINK_MODE)=' \
  > r2hub.env
umask 022
echo "  变量条数: $(wc -l < r2hub.env)（内容不打印）"
echo -n "  变量名: "; grep -o '^[A-Z_]*=' r2hub.env | tr -d '=' | tr '\n' ' '; echo

echo "==== 3) 拉取 v1.3 镜像 ===="
docker pull zhoushu1/r2hub:1.3 || { echo "❌ 拉取失败，未做任何变更"; exit 1; }
docker image inspect zhoushu1/r2hub:1.3 --format '  镜像构建时间: {{.Created}}'

echo "==== 4) 停旧容器并改名（保留回滚） ===="
docker stop r2hub >/dev/null 2>&1 && docker rename r2hub "$OLD_NAME" \
  && echo "  旧容器已改名: $OLD_NAME" || rollback "停旧容器/改名失败"

echo "==== 5) 启动 v1.3 ===="
if docker run -d --name r2hub --restart unless-stopped \
     -p 8100:8100 \
     -v /opt/r2hub/data:/data \
     --env-file /opt/r2hub/r2hub.env \
     zhoushu1/r2hub:1.3 >/dev/null; then
  NEW_UP=1
  echo "  已启动"
else
  rollback "docker run 失败"
fi

echo "==== 6) 等就绪并校验版本 ===="
OK=0
for i in $(seq 1 30); do
  sleep 2
  H=$(curl -s --max-time 3 http://127.0.0.1:8100/health 2>/dev/null || true)
  if echo "$H" | grep -q version; then
    echo "  [$i] $H"
    OK=1
    break
  fi
  echo "  [$i] ${H:-等待中...}"
done
[ "$OK" = "1" ] || rollback "90 秒内 /health 未就绪"

echo "==== 7) 数据与功能校验 ===="
docker exec r2hub python - <<'PY'
import sqlite3
c = sqlite3.connect("/data/r2hub.db")
cols = [r[1] for r in c.execute("PRAGMA table_info(buckets)")]
need = ["last_speed_kbps", "last_ttfb_ms", "last_health"]
missing = [n for n in need if n not in cols]
print("  buckets 列数:", len(cols))
print("  新增列齐全:", "✅" if not missing else ("❌ 缺 " + str(missing)))
print("  桶数量:", c.execute("SELECT COUNT(*) FROM buckets").fetchone()[0])
print("  图片数量:", c.execute("SELECT COUNT(*) FROM images").fetchone()[0])
PY

echo "  容器健康: $(docker inspect r2hub --format '{{.State.Health.Status}}')"
echo "  /docs 新章节命中数: $(curl -s --max-time 5 http://127.0.0.1:8100/docs | grep -c bucket-health)"
echo -n "  /health: "; curl -s --max-time 5 http://127.0.0.1:8100/health; echo
echo "✅ 升级完成（回滚容器保留为 $OLD_NAME，确认无误后可 docker rm $OLD_NAME）"
