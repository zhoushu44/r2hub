import datetime
import hashlib
import hmac
import importlib.util
import json
import time

spec = importlib.util.spec_from_file_location("tc", "/root/r2tools/tc.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
print("SID len", len(m.SID), "SKEY len", len(m.SKEY), "SID prefix", m.SID[:6], "SKEY prefix", m.SKEY[:4])

action, payload, service = "DescribeDomainList", {"Offset": 0, "Limit": 50}, "dnspod"
host = f"{service}.tencentcloudapi.com"
body = json.dumps(payload)
ct = "application/json; charset=utf-8"
ts = int(time.time())
date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
canonical = (
    f"POST\n/\n\ncontent-type:{ct}\nhost:{host}\nx-tc-action:{action.lower()}\n\n"
    f"content-type;host;x-tc-action\n{hashlib.sha256(body.encode()).hexdigest()}"
)
scope = f"{date}/{service}/tc3_request"
print("date", date, "scope", scope)
print("canonical repr:", repr(canonical))


def h(k, msg):
    return hmac.new(k, msg.encode(), hashlib.sha256).digest()


k = h(("TC3" + m.SKEY).encode(), date)
k = h(k, service)
k = h(k, "tc3_request")
to_sign = f"TC3-HMAC-SHA256\n{ts}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
print("sig", sig[:16], "...")

r = m.call(action, payload)
print(json.dumps(r, ensure_ascii=False)[:600])
