#!/bin/sh
# live_verify.sh — upload once and dump ops_month
python -c 'import base64;open("/tmp/t.png","wb").write(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="))'
ls -la /tmp/t.png
echo "--- upload ---"
curl -s -m 60 -X POST -H "Authorization: Bearer zs1236547" http://127.0.0.1:8100/upload -F "file=@/tmp/t.png;type=image/png" | head -c 200
echo
echo "--- ops_month ---"
curl -s -H "Authorization: Bearer zs1236547" http://127.0.0.1:8100/api/buckets | grep -o "\"ops_month\":{[^}]*}"
echo "--- counter table ---"
python -c 'import sys; sys.path.insert(0,"/app")' 2>/dev/null || true
docker exec r2hub python /tmp/bd.py 2>/dev/null | head -1 || true
