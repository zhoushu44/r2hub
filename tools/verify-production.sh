set -u
B="http://127.0.0.1:8100"
LABEL="acct2-32dxkryyt6"
KEY="images/20261204/1a23eaa226130698d8e.png"
URL="$B/f/$LABEL/$KEY"
U2="$B/b/$KEY"

echo "==== 0) 选一个 R2 里确实存在的对象 ===="
echo "  $LABEL / $KEY"

echo
echo "==== 1) 不带 Range（期望 200 + Accept-Ranges + immutable 缓存） ===="
curl -s -o /dev/null -D - --max-time 20 "$URL" | grep -Ei '^HTTP/|^accept-ranges|^content-length|^cache-control|^etag|^last-modified' | sed 's/^/    /'

echo
echo "==== 2) Range: bytes=0-1023（期望 206 + Content-Range） ===="
curl -s -o /dev/null -D - -H 'Range: bytes=0-1023' --max-time 20 "$URL" | grep -Ei '^HTTP/|^content-range|^content-length|^accept-ranges' | sed 's/^/    /'

echo
echo "==== 3) Range: bytes=-500（末尾 500 字节，期望 206） ===="
curl -s -o /dev/null -D - -H 'Range: bytes=-500' --max-time 20 "$URL" | grep -Ei '^HTTP/|^content-range' | sed 's/^/    /'

echo
echo "==== 4) Range 越界（期望 416） ===="
curl -s -o /dev/null -D - -H 'Range: bytes=999999999-' --max-time 20 "$URL" | grep -Ei '^HTTP/|^content-range' | sed 's/^/    /'

echo
echo "==== 5) HEAD（期望 200 且无 body） ===="
curl -s -I --max-time 20 "$URL" | grep -Ei '^HTTP/|^content-length|^accept-ranges' | sed 's/^/    /'

echo
echo "==== 6) /b/ 短链（LINK_MODE 默认 redirect，期望 302） ===="
curl -s -o /dev/null -D - --max-time 20 "$U2" | grep -Ei '^HTTP/|^location' | sed 's/^/    /'

echo
echo "==== 7) ★ 生产级断点续传完整性校验 ===="
TMP=/tmp/r2h-verify
rm -rf $TMP && mkdir -p $TMP
curl -s --max-time 120 "$URL" -o $TMP/full.bin
TOTAL=$(stat -c%s $TMP/full.bin)
echo "  完整下载: $TOTAL bytes"
CUT=500000
curl -s --max-time 60 -H "Range: bytes=0-$((CUT-1))" "$URL" -o $TMP/a.bin
curl -s --max-time 60 -H "Range: bytes=$CUT-" "$URL" -o $TMP/b.bin
cat $TMP/a.bin $TMP/b.bin > $TMP/resumed.bin
echo "  第一段: $(stat -c%s $TMP/a.bin) bytes  第二段: $(stat -c%s $TMP/b.bin) bytes  拼接: $(stat -c%s $TMP/resumed.bin) bytes"
S1=$(sha256sum $TMP/full.bin | cut -d' ' -f1)
S2=$(sha256sum $TMP/resumed.bin | cut -d' ' -f1)
echo "  full   sha256=$S1"
echo "  resume sha256=$S2"
if [ "$S1" = "$S2" ]; then echo "  ✅ 续传拼接与完整下载逐字节一致"; else echo "  ❌ 不一致！"; fi

echo
echo "==== 8) 8 路并发 + 每路都带 Range（模拟真实弱网重试） ===="
START=$(date +%s%N)
for i in $(seq 1 8); do
  curl -s --max-time 60 -H "Range: bytes=$((i*1000))-$((i*1000+499999))" "$URL" -o $TMP/p$i.bin &
done
wait
END=$(date +%s%N)
TOTSZ=0
for i in $(seq 1 8); do TOTSZ=$((TOTSZ + $(stat -c%s $TMP/p$i.bin))); done
MS=$(( (END-START)/1000000 ))
echo "  8 路合计 $TOTSZ bytes / ${MS}ms"
[ "$MS" -gt 0 ] && echo "  聚合吞吐: $(( TOTSZ * 1000 / MS / 1024 )) KB/s"

echo
echo "==== 9) 后台健康分级（真实数据） ===="
TOK=$(grep '^ADMIN_TOKEN=' /opt/r2hub/r2hub.env | cut -d= -f2-)
curl -s --max-time 15 -H "Authorization: Bearer $TOK" "$B/api/buckets" -o $TMP/buckets.json
docker cp $TMP/buckets.json r2hub:/tmp/buckets.json >/dev/null 2>&1
docker exec r2hub python -c '
import json
d = json.load(open("/tmp/buckets.json"))
print("  桶数:", len(d))
for b in d:
    print("   -", b["label"], "| health=", b["health"], "(", b["health_label"], ") | broken=", b["broken"],
          "| speed=", b["last_speed_kbps"], "KB/s | ttfb=", b["last_ttfb_ms"], "ms | files=", b["platform_count"])
'

echo
echo "==== 10) 触发一次巡检，验证测速探针真的写库 ===="
curl -s --max-time 120 -X POST -H "Authorization: Bearer $TOK" "$B/api/buckets/check_all" -o /dev/null -w "  check_all HTTP=%{http_code}\n"
sleep 2
curl -s --max-time 15 -H "Authorization: Bearer $TOK" "$B/api/buckets" -o $TMP/b2.json
docker cp $TMP/b2.json r2hub:/tmp/b2.json >/dev/null 2>&1
docker exec r2hub python -c '
import json
d = json.load(open("/tmp/b2.json"))
for b in d:
    print("   -", b["label"], "| health=", b["health"], "| speed=", round(b["last_speed_kbps"],1),
          "KB/s | ttfb=", b["last_ttfb_ms"], "ms | 状态:", (b["last_status"] or "")[:70])
'
rm -rf $TMP
