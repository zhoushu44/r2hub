"""DNSPod helper run inside python:3.13-slim with tencentcloud-sdk-python-dnspod installed.
Usage: python dns.py <action> [json]
  list                      -> DescribeDomainList
  records <domain>          -> DescribeRecordList
  add <domain> <sub> <type> <value>  -> CreateRecord
  del <domain> <recordId>   -> DeleteRecord
"""
import json
import os
import sys

from tencentcloud.common import credential
from tencentcloud.dnspod.v20210323 import dnspod_client, models

SID = open("/root/.tc/secret_id").read().strip()
SKEY = open("/root/.tc/secret_key").read().strip()
cli = dnspod_client.DnspodClient(credential.Credential(SID, SKEY), "")


def run(action, *a):
    if action == "list":
        req = models.DescribeDomainListRequest()
        req.Offset, req.Limit = 0, 100
        d = json.loads(cli.DescribeDomainList(req).to_json_string())
        return [{"name": x["Name"], "status": x.get("Status"), "grade": x.get("Grade")} for x in d.get("DomainList", [])]
    if action == "records":
        req = models.DescribeRecordListRequest()
        req.Domain = a[0]
        d = json.loads(cli.DescribeRecordList(req).to_json_string())
        return [{"id": r["RecordId"], "name": r["Name"], "type": r["Type"], "value": r["Value"][:80], "line": r.get("Line"), "ttl": r.get("TTL")} for r in d.get("RecordList", [])]
    if action == "add":
        req = models.CreateRecordRequest()
        req.Domain, req.SubDomain, req.RecordType, req.RecordLine, req.Value = a[0], a[1], a[2], "默认", a[3]
        d = json.loads(cli.CreateRecord(req).to_json_string())
        return {"RecordId": d.get("RecordId")}
    if action == "del":
        req = models.DeleteRecordRequest()
        req.Domain, req.RecordId = a[0], int(a[1])
        return json.loads(cli.DeleteRecord(req).to_json_string())
    raise SystemExit("unknown action")


if __name__ == "__main__":
    try:
        print(json.dumps(run(sys.argv[1], *sys.argv[2:]), ensure_ascii=False, indent=1))
    except Exception as e:  # noqa: BLE001
        print("ERR:", str(e)[:500])
        sys.exit(1)
