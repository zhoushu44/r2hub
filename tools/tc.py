#!/usr/bin/env python3
"""Minimal Tencent Cloud TC3 signer + DNSPod calls. Usage:
  tc.py DescribeDomains '{}'
  tc.py DescribeRecord '{"Domain":"x.com"}'
  tc.py CreateRecord '{"Domain":"x.com","RecordType":"CNAME",...}'
Credentials read from /root/.tc/secret_id and /root/.tc/secret_key.
"""
import datetime
import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.request

SID = open("/root/.tc/secret_id").read().strip()
SKEY = open("/root/.tc/secret_key").read().strip()


def call(action, payload, service="dnspod", version="2021-03-23"):
    host = f"{service}.tencentcloudapi.com"
    body = json.dumps(payload)
    ct = "application/json; charset=utf-8"
    ts = int(time.time())
    date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")  # noqa: DTZ005
    canonical = (
        f"POST\n/\n\ncontent-type:{ct}\nhost:{host}\nx-tc-action:{action.lower()}\n\n"
        f"content-type;host;x-tc-action\n{hashlib.sha256(body.encode()).hexdigest()}"
    )
    scope = f"{date}/{service}/tc3_request"
    to_sign = f"TC3-HMAC-SHA256\n{ts}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"

    def h(key, msg):
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    k = h(("TC3" + SKEY).encode(), date)
    k = h(k, service)
    k = h(k, "tc3_request")
    sig = hmac.new(h(k, scope), to_sign.encode(), hashlib.sha256).hexdigest()
    auth = (
        f"TC3-HMAC-SHA256 Credential={SID}/{scope}, "
        f"SignedHeaders=content-type;host;x-tc-action, Signature={sig}"
    )
    req = urllib.request.Request(
        f"https://{host}",
        data=body.encode(),
        headers={
            "Authorization": auth,
            "Content-Type": ct,
            "Host": host,
            "X-TC-Action": action,
            "X-TC-Timestamp": str(ts),
            "X-TC-Version": version,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"HTTPError": e.code, "body": e.read().decode(errors="replace")[:800]}


if __name__ == "__main__":
    action = sys.argv[1]
    payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    print(json.dumps(call(action, payload), ensure_ascii=False, indent=1))
