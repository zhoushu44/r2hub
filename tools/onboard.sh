#!/bin/sh
# onboard.sh — one-shot onboarding of a Cloudflare account + DNSHE domain into r2hub.
#
#   onboard.sh <label> <subdomain> <cf_email> <cf_global_key> <bucket_name> <dnshe_api_key> <dnshe_api_secret> [r2hub_url] [r2hub_token]
#
# Steps: DNSHE register → CF add zone → DNSHE NS → CF wait active → CF create bucket
#        → CF attach custom domain → CF create account token → derive S3 AK/SK → r2hub import → verify.
# All secrets are read from args/env and never printed.
set -u
LABEL="$1"; SUB="$2"; CF_EMAIL="$3"; CF_KEY="$4"; BUCKET="$5"; DKEY="$6"; DSEC="$7"
R2HUB="${8:-http://127.0.0.1:8100}"; R2TOK="${9:-$(cat /opt/r2hub/admin_token 2>/dev/null)}"
ROOT="${ROOT_DOMAIN:-de5.net}"
DOMAIN="$SUB.$ROOT"; PUB="img.$DOMAIN"; ZONE_ID_FILE="/root/.cf/zones/$LABEL.zone"
mkdir -p /root/.cf/zones; chmod 700 /root/.cf

cf() { # cf METHOD path [json]
  if [ "$1" = GET ]; then curl -s -m 30 -H "X-Auth-Email: $CF_EMAIL" -H "X-Auth-Key: $CF_KEY" "https://api.cloudflare.com/client/v4$2"
  else curl -s -m 30 -X "$1" -H "X-Auth-Email: $CF_EMAIL" -H "X-Auth-Key: $CF_KEY" -H "Content-Type: application/json" -d "${3:-{}}" "https://api.cloudflare.com/client/v4$2"; fi
}
dnshe() { # dnshe endpoint action method json [extra]
  U="https://api005.dnshe.com/index.php?m=domain_hub&endpoint=$1&action=$2${5:+&$5}"
  if [ "$3" = GET ]; then curl -s -m 20 -H "X-API-Key: $DKEY" -H "X-API-Secret: $DSEC" "$U"
  else curl -s -m 20 -X "$3" -H "X-API-Key: $DKEY" -H "X-API-Secret: $DSEC" -H "Content-Type: application/json" -d "${4:-{}}" "$U"; fi
}
j() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }
step() { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }

step "0. CF account id + verify key"
ACCT=$(cf GET /accounts | j "d['result'][0]['id']") || { echo "CF auth failed"; exit 1; }
echo "account=$ACCT"

step "1. CF add zone $DOMAIN (get NS)"
Z=$(cf POST /zones "{\"name\":\"$DOMAIN\",\"account\":{\"id\":\"$ACCT\"},\"type\":\"full\"}")
if echo "$Z" | grep -q '"success":true'; then ZID=$(echo "$Z" | j "d['result']['id']"); NS=$(echo "$Z" | j "' '.join(d['result']['name_servers'])")
else ZID=$(cf GET "/zones?name=$DOMAIN" | j "d['result'][0]['id'] if d['result'] else ''"); [ -z "$ZID" ] && { echo "zone create failed: $Z"; exit 1; }; NS=$(cf GET "/zones/$ZID" | j "' '.join(d['result']['name_servers'])"); fi
echo "$ZID" > "$ZONE_ID_FILE"; echo "zone=$ZID ns=$NS"

step "2. DNSHE register $SUB.$ROOT (skip if exists)"
R=$(dnshe subdomains register POST "{\"subdomain\":\"$SUB\",\"rootdomain\":\"$ROOT\"}")
SID=$(echo "$R" | j "d.get('subdomain_id') or 0")
if [ "$SID" = "0" ]; then SID=$(dnshe subdomains list GET "" "search=$SUB" | j "[x['id'] for x in d['subdomains'] if x['full_domain']=='$DOMAIN'][0]"); echo "already registered id=$SID"; else echo "registered id=$SID"; fi

step "3. DNSHE: replace records with NS -> CF"
for rid in $(dnshe dns_records list GET "" "subdomain_id=$SID" | j "' '.join(str(r['id']) for r in d.get('records',[]))"); do dnshe dns_records delete POST "{\"id\":$rid}" >/dev/null; done
for ns in $NS; do dnshe dns_records create POST "{\"subdomain_id\":$SID,\"type\":\"NS\",\"name\":\"@\",\"content\":\"$ns\",\"ttl\":600}" >/dev/null; done
echo "NS set"

step "4. wait CF zone active (max 10 min)"
i=0; while [ $i -lt 60 ]; do S=$(cf GET "/zones/$ZID" | j "d['result']['status']"); [ "$S" = active ] && break; cf PUT "/zones/$ZID/activation_check" >/dev/null; sleep 10; i=$((i+1)); done
[ "$S" = active ] || { echo "zone not active ($S)"; exit 1; }; echo "zone active"

step "5. CF create bucket $BUCKET"
cf POST "/accounts/$ACCT/r2/buckets" "{\"name\":\"$BUCKET\",\"locationHint\":\"apac\",\"storageClass\":\"Standard\"}" | grep -q '"success":true' && echo "bucket ok" || echo "bucket exists/other"

step "6. attach $PUB -> $BUCKET"
cf POST "/accounts/$ACCT/r2/buckets/$BUCKET/domains/custom" "{\"domain\":\"$PUB\",\"zoneId\":\"$ZID\",\"enabled\":true}" | grep -q '"success":true' && echo "domain attached" || { echo "attach failed"; exit 1; }

step "7. create account token (R2 write) -> derive S3 AK/SK"
PG=$(cf GET "/accounts/$ACCT/tokens/permission_groups" | j "[g['id'] for g in d['result'] if g['name']=='Workers R2 Storage Write'][0]")
T=$(cf POST "/accounts/$ACCT/tokens" "{\"name\":\"r2hub-$LABEL\",\"policies\":[{\"effect\":\"allow\",\"resources\":{\"com.cloudflare.api.account.$ACCT\":\"*\"},\"permission_groups\":[{\"id\":\"$PG\"}]}]}")
AK=$(echo "$T" | j "d['result']['id']"); SK=$(echo "$T" | j "__import__('hashlib').sha256(d['result']['value'].encode()).hexdigest()")
echo "token ok"

step "8. import into r2hub"
B=$(curl -s -X POST -H "Authorization: Bearer $R2TOK" -H "Content-Type: application/json" "$R2HUB/api/buckets" \
  -d "{\"label\":\"$LABEL\",\"account_id\":\"$ACCT\",\"access_key_id\":\"$AK\",\"secret_access_key\":\"$SK\",\"bucket\":\"$BUCKET\",\"endpoint\":\"\",\"public_base_url\":\"https://$PUB\",\"path_style\":true,\"enabled\":true}")
echo "r2hub: $B"

step "9. verify"
curl -s -X POST -H "Authorization: Bearer $R2TOK" "$R2HUB/api/buckets/$(echo "$B" | j "d.get('id',0)")/test"; echo
echo "public: $(curl -s -m 15 -o /dev/null -w '%{http_code}' "https://$PUB/") (000/403 until cert issued, ~1-5 min)"
echo "DONE $LABEL https://$PUB"
