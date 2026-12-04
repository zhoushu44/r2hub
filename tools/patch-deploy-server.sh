set -u
# 在服务器上用「派生镜像」把两个改动的源文件叠到现成镜像上：
#   FROM zhoushu1/r2hub:1.3 + COPY main.py s3util.py
# 不走 pip、不需要访问 PyPI，秒级完成；等 GitHub 恢复后重新用 CI 镜像覆盖即可。
STAMP=$(date +%Y%m%d-%H%M%S)
PD=/opt/r2hub/patch
mkdir -p $PD

echo "==== 1) 准备构建上下文 ===="
ls -l $PD/main.py $PD/s3util.py | sed 's/^/  /'
cat > $PD/Dockerfile <<'EOF'
FROM zhoushu1/r2hub:1.3
COPY main.py s3util.py /app/
EOF
echo "  Dockerfile:"
sed 's/^/    /' $PD/Dockerfile

echo "==== 2) 构建派生镜像 ===="
TAG="zhoushu1/r2hub:1.3-p1"
docker build -t "$TAG" $PD 2>&1 | tail -6 | sed 's/^/  /'
docker image inspect "$TAG" --format '  镜像: {{.RepoTags}} 大小 {{.Size}}' 2>/dev/null

echo "==== 3) 换容器（保留旧容器回滚） ===="
docker stop r2hub >/dev/null 2>&1
docker rename r2hub "r2hub-before-$STAMP"
docker run -d --name r2hub --restart unless-stopped -p 8100:8100 \
  -v /opt/r2hub/data:/data --env-file /opt/r2hub/r2hub.env "$TAG" >/dev/null && echo "  已启动 $TAG"

echo "==== 4) 等就绪 ===="
for i in $(seq 1 25); do
  H=$(curl -s --max-time 3 http://127.0.0.1:8100/health)
  case "$H" in *'"version":"1.3"'*) echo "  [$i] $H"; break;; esac
  echo "  [$i] 等待中..."
  sleep 2
done

echo "==== 5) 关键校验 ===="
docker inspect r2hub --format '  容器健康: {{.State.Health.Status}}'
docker exec r2hub python -c '
import sys; sys.path.insert(0, "/app")
import main, s3util
print("  AUTH_ERROR_MARKS 含 credential:", "credential" in main.AUTH_ERROR_MARKS)
print("  _is_auth_error(400 InvalidArgument + Credential...):",
      main._is_auth_error("400 InvalidArgument Credential access key has length 19, should be 32"))
print("  _is_auth_error(400 400):", main._is_auth_error("400 400"))
import inspect
src = inspect.getsource(s3util.head_bucket)
print("  head_bucket 带回捞:", "list_objects_v2" in src and "Message" in src)
'
echo "  /health: $(curl -s --max-time 5 http://127.0.0.1:8100/health)"
echo "  /docs 章节: $(curl -s --max-time 5 http://127.0.0.1:8100/docs | grep -c 'id=\"range\"\\|id=\"bucket-health\"')"
echo "✅ 补丁已上线（回滚容器 r2hub-before-$STAMP；GitHub 恢复后请用 CI 镜像重新覆盖）"
