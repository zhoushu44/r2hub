#!/bin/sh
# cf.sh — Cloudflare REST helper using Global API Key.
# Usage: cf.sh METHOD /path [json-body]    (path relative to https://api.cloudflare.com/client/v4)
D=/root/.cf/acct_1bc18ded
M="$1"; P="$2"; B="$3"
if [ "$M" = "GET" ]; then
  curl -s -m 30 -H "X-Auth-Email: $(cat $D/email)" -H "X-Auth-Key: $(cat $D/global_key)" "https://api.cloudflare.com/client/v4$P"
else
  curl -s -m 30 -X "$M" -H "X-Auth-Email: $(cat $D/email)" -H "X-Auth-Key: $(cat $D/global_key)" -H "Content-Type: application/json" -d "$B" "https://api.cloudflare.com/client/v4$P"
fi
echo
