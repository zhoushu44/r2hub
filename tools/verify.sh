#!/bin/sh
# verify.sh <bucket-label> <public-base> — upload via r2hub, wait for cert, verify public URL + short link
LABEL="$1"; PUB="$2"
H="Authorization: Bearer zs1236547"
UP=$(curl -s -m 60 -X POST -H "$H" "http://127.0.0.1:8100/upload?bucket=$LABEL" -F "file=@/tmp/t.png;type=image/png")
echo "upload: $UP"
KEY=$(echo "$UP" | sed -n 's/.*"key":"\([^"]*\)".*/\1/p')
echo "key=$KEY"
[ -z "$KEY" ] && exit 1
i=0
while [ $i -lt 9 ]; do
  i=$((i+1))
  R=$(curl -s -m 15 -o /dev/null -w '%{http_code}' "$PUB/$KEY")
  echo "try $i: http=$R"
  [ "$R" = "200" ] && break
  sleep 10
done
curl -s -m 15 -o /dev/null -w "PUBLIC: http=%{http_code} bytes=%{size_download} type=%{content_type}\n" "$PUB/$KEY"
curl -s -m 15 -o /dev/null -w "SHORT /b/: http=%{http_code} -> %{redirect_url}\n" "http://127.0.0.1:8100/b/$KEY"
