"""Cloudflare control-plane client + provisioning logic for auto-onboarding.

Everything here talks to https://api.cloudflare.com/client/v4 with a Global API Key
(email + key). It is only used by /api/buckets/provision — the normal upload path never
touches this module.
"""
import hashlib
import json
import logging
import time
import urllib.error
import urllib.request

log = logging.getLogger("uvicorn.error")
CF_API = "https://api.cloudflare.com/client/v4"


class CFError(Exception):
    pass


class CF:
    def __init__(self, email: str, key: str, api_token: str = ""):
        self.email, self.key, self.api_token = email.strip(), key.strip(), api_token.strip()

    def _req(self, method: str, path: str, body=None, timeout=30):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            CF_API + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", **(
                {"X-Auth-Email": self.email, "X-Auth-Key": self.key}
                if self.key else {"Authorization": f"Bearer {self.api_token}"}
            )},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                j = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                j = json.loads(e.read())
            except Exception:  # noqa: BLE001
                raise CFError(f"CF HTTP {e.code}") from e
        except Exception as e:  # noqa: BLE001
            raise CFError(f"CF 请求失败: {str(e)[:120]}") from e
        if not j.get("success"):
            errs = j.get("errors") or [{"message": "unknown"}]
            raise CFError("; ".join(f"{e.get('code', '')} {e.get('message', '')}".strip() for e in errs)[:200])
        return j.get("result")

    # ---- accounts / zones ----
    def account_id(self) -> str:
        accts = self._req("GET", "/accounts")
        if not accts:
            raise CFError("该 Key 下没有任何 CF 账号")
        return accts[0]["id"]

    def zone_by_name(self, name: str):
        r = self._req("GET", f"/zones?name={name}")
        return r[0] if r else None

    def zone_create(self, name: str, account_id: str):
        return self._req("POST", "/zones", {"name": name, "account": {"id": account_id}, "type": "full"})

    def zone_get(self, zone_id: str):
        return self._req("GET", f"/zones/{zone_id}")

    def zone_activation_check(self, zone_id: str):
        return self._req("PUT", f"/zones/{zone_id}/activation_check", {})

    def enable_image_transformations(self, zone_id: str):
        """Enable the zone URL interface; does not change an Images billing plan."""
        return self._req("PATCH", f"/zones/{zone_id}/settings/transformations", {"value": "on"})

    def zone_wait_active(self, zone_id: str, timeout_s: int = 600, poll_s: int = 10) -> dict:
        """Poll until status == active. Returns the zone dict. Raises CFError on timeout."""
        deadline = time.time() + timeout_s
        z = self.zone_get(zone_id)
        while z.get("status") != "active":
            if time.time() > deadline:
                raise CFError(f"zone {z.get('name')} 在 {timeout_s}s 内未激活（当前 {z.get('status')}），请检查 NS 是否已指向 {z.get('name_servers')}")
            try:
                self.zone_activation_check(zone_id)
            except CFError:
                pass
            time.sleep(poll_s)
            z = self.zone_get(zone_id)
        return z

    # ---- r2 ----
    def bucket_create(self, account_id: str, name: str, location: str = "apac"):
        return self._req("POST", f"/accounts/{account_id}/r2/buckets", {"name": name, "locationHint": location, "storageClass": "Standard"})

    def bucket_exists(self, account_id: str, name: str) -> bool:
        r = self._req("GET", f"/accounts/{account_id}/r2/buckets")
        return any(b["name"] == name for b in (r or {}).get("buckets", []))

    def bucket_domain_attach(self, account_id: str, bucket: str, domain: str, zone_id: str):
        return self._req("POST", f"/accounts/{account_id}/r2/buckets/{bucket}/domains/custom", {"domain": domain, "zoneId": zone_id, "enabled": True})

    def bucket_domain_status(self, account_id: str, bucket: str) -> dict:
        r = self._req("GET", f"/accounts/{account_id}/r2/buckets/{bucket}/domains/custom")
        out = {}
        for d in (r or {}).get("domains", []):
            st = d.get("status") or {}
            out[d["domain"]] = {"ssl": st.get("ssl"), "ownership": st.get("ownership"), "enabled": d.get("enabled")}
        return out

    # ---- tokens -> S3 creds ----
    def _r2_write_pg(self, account_id: str) -> str:
        groups = self._req("GET", f"/accounts/{account_id}/tokens/permission_groups")
        for g in groups:
            if g.get("name") == "Workers R2 Storage Write":
                return g["id"]
        raise CFError("找不到 permission group 'Workers R2 Storage Write'")

    def token_create_s3(self, account_id: str, name: str) -> dict:
        """Create an Account API Token with R2 write; derive S3 creds per CF docs:
        access_key_id = token.id, secret_access_key = sha256(token.value)."""
        pg = self._r2_write_pg(account_id)
        t = self._req("POST", f"/accounts/{account_id}/tokens", {
            "name": name,
            "policies": [{
                "effect": "allow",
                "resources": {f"com.cloudflare.api.account.{account_id}": "*"},
                "permission_groups": [{"id": pg}],
            }],
        })
        return {
            "token_id": t["id"],
            "access_key_id": t["id"],
            "secret_access_key": hashlib.sha256(t["value"].encode()).hexdigest(),
        }


def provision(cfg: dict, on_progress=None) -> dict:
    """Full onboarding. cfg keys:
      label, cf_email, cf_global_key, bucket (optional -> 'img-<label>'),
      zone_name (optional; with dnshe_* it gets registered automatically),
      dnshe_api_key, dnshe_api_secret (optional -> auto register zone via DNSHE),
      root_domain (default de5.net), wait_zone (default True)
    Returns dict with everything needed to insert into r2hub.
    """
    def prog(msg):
        log.info(f"[provision:{cfg['label']}] {msg}")
        if on_progress:
            on_progress(msg)

    cf = CF(cfg["cf_email"], cfg["cf_global_key"])
    label = cfg["label"].strip()
    acct = cfg.get("account_id") or cf.account_id()
    prog(f"account_id={acct}")

    zone_name = cfg.get("zone_name") or f"{label}.{cfg.get('root_domain', 'de5.net')}"
    bucket = cfg.get("bucket") or f"img-{label}"
    # Hostname under the zone: img.<zone> by default, but if that host is already bound to
    # another bucket (zone reuse) fall back to <label>.<zone> so each bucket gets its own host.
    public_host = cfg.get("public_host") or f"img.{zone_name}"

    # 1. DNSHE: register + delegate NS to CF (if creds given)
    if cfg.get("dnshe_api_key") and cfg.get("dnshe_api_secret"):
        from dnshe import DNSHE

        d = DNSHE(cfg["dnshe_api_key"], cfg["dnshe_api_secret"])
        sub, root = zone_name.split(".", 1)
        sid = d.subdomain_id(sub, root) or d.register(sub, root)
        prog(f"DNSHE subdomain id={sid}")
        z = cf.zone_by_name(zone_name) or cf.zone_create(zone_name, acct)
        ns = z["name_servers"]
        d.delegate(sid, ns)
        prog(f"NS delegated to {ns}")
    else:
        z = cf.zone_by_name(zone_name) or cf.zone_create(zone_name, acct)

    zone_id = z["id"]
    if cfg.get("wait_zone", True):
        prog("waiting for zone active…")
        z = cf.zone_wait_active(zone_id, timeout_s=int(cfg.get("zone_timeout", 600)))
    prog(f"zone {zone_name} active")

    # 2. bucket
    if not cf.bucket_exists(acct, bucket):
        cf.bucket_create(acct, bucket)
        prog(f"bucket {bucket} created")
    else:
        prog(f"bucket {bucket} exists")

    # 3. custom domain (handle host already bound elsewhere)
    try:
        cf.bucket_domain_attach(acct, bucket, public_host, zone_id)
    except CFError as e:
        if "already in use" in str(e).lower() or "10052" in str(e):
            public_host = f"{label}.{zone_name}"
            prog(f"{cfg.get('public_host') or 'img.' + zone_name} taken, using {public_host}")
            cf.bucket_domain_attach(acct, bucket, public_host, zone_id)
        else:
            raise
    prog(f"domain {public_host} attached")

    # Zone settings are shared by every hostname in the zone. Only touch the
    # explicitly selected zone when its ownership and hostname match.
    try:
        zone_account = (z.get("account") or {}).get("id")
        zone_actual = (z.get("name") or "").rstrip(".").lower()
        host_actual = public_host.rstrip(".").lower()
        if zone_account != acct or not zone_actual or not (host_actual == zone_actual or host_actual.endswith("." + zone_actual)):
            raise CFError("无法确认域名所属 Zone 及账号，已跳过图片转换配置")
        setting = cf.enable_image_transformations(zone_id) or {}
        if setting.get("value") != "on":
            raise CFError("Cloudflare 未确认图片转换已开启")
        image_transformations = {"status": "enabled", "message": "Zone 图片转换接口已开启；实际可用性仍需用图片链接验证"}
        prog("zone image transformations enabled")
    except Exception:  # noqa: BLE001 -- optional configuration must not block onboarding
        image_transformations = {"status": "failed", "message": "图片转换未能自动开启，请检查 Zone 归属、权限和 Cloudflare 设置"}
        prog("zone image transformations could not be enabled; continuing")

    # 4. token -> s3 creds
    s3 = cf.token_create_s3(acct, f"r2hub-{label}")
    prog("account token created, S3 creds derived")

    return {
        "label": label,
        "account_id": acct,
        "access_key_id": s3["access_key_id"],
        "secret_access_key": s3["secret_access_key"],
        "bucket": bucket,
        "endpoint": "",
        "public_base_url": f"https://{public_host}",
        "zone_id": zone_id,
        "zone_name": zone_name,
        "image_transformations": image_transformations,
        "token_id": s3["token_id"],
    }
