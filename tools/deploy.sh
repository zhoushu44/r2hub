#!/bin/sh
# r2hub 服务器升级脚本 —— 在 VPS 上、仓库目录里执行
#   sh tools/deploy.sh
#
# 做的事：拉代码 → 重建镜像 → 滚动重启 → 轮询 /health 确认新版本真的起来了
# 失败时不会静默：打印日志尾部并给出回滚命令。
set -e

EXPECT_VER="${EXPECT_VER:-1.3}"
PORT="${PORT:-8100}"
cd "$(dirname "$0")/.."

echo "==== 1/5 记录当前状态 ===="
OLD_HEALTH=$(curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health" 2>/dev/null || echo '(无响应)')
echo "  当前 /health: $OLD_HEALTH"

echo "==== 2/5 备份数据（PG 走 pg_dump，SQLite 直接拷文件） ===="
STAMP=$(date +%Y%m%d-%H%M%S)
if [ -f data/r2hub.db ]; then
  cp data/r2hub.db "data/r2hub.db.bak-$STAMP"
  echo "  SQLite 已备份: data/r2hub.db.bak-$STAMP"
elif docker compose ps --services 2>/dev/null | grep -q '^postgres$'; then
  docker compose exec -T postgres pg_dump -U r2hub r2hub > "data/pg-backup-$STAMP.sql" 2>/dev/null \
    && echo "  PG 已备份: data/pg-backup-$STAMP.sql" \
    || echo "  ⚠️ PG 备份失败（继续，但要知悉）"
else
  echo "  未发现数据库文件，跳过"
fi

echo "==== 3/5 拉取代码 ===="
git pull --ff-only

echo "==== 4/5 重建并重启 ===="
docker compose build r2hub
docker compose up -d r2hub

echo "==== 5/5 等待就绪并校验版本 ===="
i=0
while [ $i -lt 30 ]; do
  i=$((i+1))
  sleep 2
  H=$(curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health" 2>/dev/null || true)
  if echo "$H" | grep -q "\"version\":\"$EXPECT_VER\""; then
    echo "  $H"
    echo ""
    echo "✅ 升级成功，当前版本 $EXPECT_VER"
    echo "   对外校验: curl -s https://<你的域名>/health"
    exit 0
  fi
  echo "  [$i/30] ${H:-等待中...}"
done

echo ""
echo "❌ 90 秒内未探到 version=$EXPECT_VER，升级可能失败。"
echo "---- 最近日志 ----"
docker compose logs --tail=60 r2hub || true
echo ""
echo "回滚："
echo "  git reset --hard HEAD@{1} && docker compose build r2hub && docker compose up -d r2hub"
if [ -f "data/pg-backup-$STAMP.sql" ]; then
  echo "  如需回滚数据库：docker compose exec -T postgres psql -U r2hub r2hub < data/pg-backup-$STAMP.sql"
fi
exit 1
