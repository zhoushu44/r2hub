#!/bin/sh
# DNSHE API helper. Usage: dnshe.sh <endpoint> <action> [method] [json-body] [extra-query]
D=/root/.dnshe
BASE="https://api005.dnshe.com/index.php?m=domain_hub"
EP="$1"; ACT="$2"; METHOD="${3:-GET}"; BODY="$4"; EXTRA="$5"
URL="$BASE&endpoint=$EP&action=$ACT${EXTRA:+&$EXTRA}"
if [ "$METHOD" = "GET" ]; then
  curl -s -m 20 -H "X-API-Key: $(cat $D/api_key)" -H "X-API-Secret: $(cat $D/api_secret)" "$URL"
else
  curl -s -m 20 -X "$METHOD" -H "X-API-Key: $(cat $D/api_key)" -H "X-API-Secret: $(cat $D/api_secret)" -H "Content-Type: application/json" -d "$BODY" "$URL"
fi
echo
