"""Minimal DNSHE Free Domain API client (v2.0). Header auth, no signing.
Docs: https://my.dnshe.com/knowledgebase/13/DNSHE-Free-Domain-API-User-Guide-V2.0.html
Rate limit: 30 req/min per key.
"""
import json
import urllib.error
import urllib.request

DNSHE_API = "https://api005.dnshe.com/index.php?m=domain_hub"


class DNSHEError(Exception):
    pass


class DNSHE:
    def __init__(self, api_key: str, api_secret: str):
        self.h = {"X-API-Key": api_key.strip(), "X-API-Secret": api_secret.strip(), "Content-Type": "application/json"}

    def _req(self, method: str, endpoint: str, action: str, body=None, extra: str = ""):
        url = f"{DNSHE_API}&endpoint={endpoint}&action={action}" + (f"&{extra}" if extra else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=self.h)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                j = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise DNSHEError(f"DNSHE HTTP {e.code}: {e.read()[:120]!r}") from e
        except Exception as e:  # noqa: BLE001
            raise DNSHEError(f"DNSHE 请求失败: {str(e)[:120]}") from e
        if not j.get("success"):
            raise DNSHEError((j.get("message") or json.dumps(j.get("errors")))[:200])
        return j

    # ---- subdomains ----
    def subdomain_id(self, sub: str, root: str):
        r = self._req("GET", "subdomains", "list", extra=f"search={sub}&rootdomain={root}")
        for x in r.get("subdomains", []):
            if x.get("full_domain") == f"{sub}.{root}":
                return x["id"]
        return None

    def register(self, sub: str, root: str) -> int:
        r = self._req("POST", "subdomains", "register", {"subdomain": sub, "rootdomain": root})
        return int(r["subdomain_id"])

    def quota(self) -> dict:
        return self._req("GET", "quota", "list").get("quota", {})

    # ---- records ----
    def records(self, sid: int):
        return self._req("GET", "dns_records", "list", extra=f"subdomain_id={sid}").get("records", [])

    def record_create(self, sid: int, rtype: str, content: str, name: str = "@", ttl: int = 600):
        return self._req("POST", "dns_records", "create", {"subdomain_id": sid, "type": rtype, "name": name, "content": content, "ttl": ttl})

    def record_delete(self, rid):
        return self._req("POST", "dns_records", "delete", {"id": rid})

    def delegate(self, sid: int, nameservers: list):
        """Replace all records of this subdomain with NS records pointing to nameservers."""
        for r in self.records(sid):
            self.record_delete(r["id"])
        for ns in nameservers:
            self.record_create(sid, "NS", ns)
