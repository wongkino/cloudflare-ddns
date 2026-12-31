#!/usr/bin/env python3
"""Point configured names at this host's current public IPv4 and IPv6.

The host's default route is the active WAN. When that path fails over, the
next check sees the new address and updates every name in A_RECORDS.
RECORD_TYPES chooses A, AAAA, or both. A records follow the public IPv4, and
AAAA records follow the public IPv6. A selected family is left unchanged when
that public address cannot be read.
"""

import errno
import ipaddress
import json
import os
import re
import signal
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

CLOUDFLARE_CTX = ssl.create_default_context()
STOP = False
IPV4_SOURCES = (
    "https://api4.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://v4.ident.me",
)
IPV6_SOURCES = (
    "https://api6.ipify.org",
    "https://ipv6.icanhazip.com",
    "https://v6.ident.me",
)
# 可公布的 IPv6 只會在 2000::/3，再扣掉其中的特殊用途區段：
# 協定保留（含 Teredo、ORCHID）、說明用、6to4。
IPV6_GLOBAL = ipaddress.ip_network("2000::/3")
IPV6_BLOCKED = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20")
)
# 整段網路或這個位址族不可用時才停止後續查詢站。
# 單一主機不可達（EHOSTUNREACH）要改試下一個來源。
FATAL_UNREACHABLE = {
    errno.ENETUNREACH,
    errno.EAFNOSUPPORT,
    errno.EADDRNOTAVAIL,
}


def log(message):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} {message}", flush=True)


def env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} 必須是整數")
    if value <= 0:
        raise SystemExit(f"{name} 必須大於 0")
    return value


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"缺少環境變數 {name}")
    return value


def env_bool(name, default=False):
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    raise SystemExit(f"{name} 只能是 true 或 false")


def apprise_urls(raw):
    urls = []
    for part in raw.split():
        parsed = urllib.parse.urlparse(part)
        if parsed.scheme in {"http", "https"} and parsed.path.startswith("/notify/"):
            token = parsed.path[len("/notify/") :].strip("/")
            scheme = "apprises" if parsed.scheme == "https" else "apprise"
            urls.append(f"{scheme}://{parsed.netloc}/{token}")
        elif part:
            urls.append(part)
    return urls


def notice_text(ipv4, ipv6, changes):
    lines = []
    if ipv4:
        lines.append(f"Current public IPv4: {ipv4}")
    if ipv6:
        lines.append(f"Current public IPv6: {ipv6}")
    for change in changes:
        before = change["before"] or "(new record)"
        lines.append(f"{change['name']} {change['type']}: {before} → {change['after']}")
    return "IP changed", "\n".join(lines)


def same_ip(left, right):
    try:
        return ipaddress.ip_address(str(left).strip()) == ipaddress.ip_address(str(right).strip())
    except ValueError:
        return False


def send_notice(urls, title, body):
    if not urls:
        return
    import apprise

    notifier = apprise.Apprise()
    added = False
    for url in urls:
        if notifier.add(url):
            added = True
        else:
            log("有一個 Apprise 網址無法使用，已略過")
    if not added:
        log("沒有可用的 Apprise 網址，通知未發送")
        return
    if notifier.notify(title=title, body=body):
        log("已發送 IP 變更通知")
    else:
        log("Apprise 通知發送失敗")


def split_list(raw):
    """拆開逗號（含全形）或換行分隔的清單，去掉空白、結尾的點與重複項目。"""
    parts = (part.strip().rstrip(".").lower() for part in re.split(r"[,，\n]", raw or ""))
    return list(dict.fromkeys(part for part in parts if part))


def domains(raw):
    found = split_list(raw)
    if not found:
        raise SystemExit("DOMAIN 至少要有一個網域")
    return found


def zone_ids(raw, count):
    text = (raw or "").strip()
    if not text:
        return [""] * count
    found = [part.strip() for part in text.replace("，", ",").split(",")]
    if len(found) != count or any(not part for part in found):
        raise SystemExit("CLOUDFLARE_ZONE_ID 必須和 DOMAIN 一一對應，或整段留空")
    return found


def record_names(raw, domain_list):
    parts = split_list(raw)
    if not parts:
        if (raw or "").strip():
            raise SystemExit("A_RECORDS 沒有可用的名稱")
        parts = ["@"]
    grouped = {domain: [] for domain in domain_list}
    for part in parts:
        if part == "@" or "." not in part:
            for domain in domain_list:
                name = domain if part == "@" else f"{part}.{domain}"
                if name not in grouped[domain]:
                    grouped[domain].append(name)
            continue
        matched = [
            domain
            for domain in domain_list
            if part == domain or part.endswith("." + domain)
        ]
        if not matched:
            raise SystemExit(f"{part} 不在這些 zone：{', '.join(domain_list)}")
        domain = max(matched, key=len)
        if part not in grouped[domain]:
            grouped[domain].append(part)
    empty = [domain for domain, names in grouped.items() if not names]
    if empty:
        raise SystemExit(f"{', '.join(empty)} 沒有要更新的名稱")
    return grouped


def record_types(raw):
    if not (raw or "").strip():
        return ["A", "AAAA"]
    selected = [part.upper() for part in split_list(raw)]
    if not selected:
        raise SystemExit("RECORD_TYPES 至少要有 A 或 AAAA")
    if not set(selected) <= {"A", "AAAA"}:
        raise SystemExit("RECORD_TYPES 只能是 A、AAAA，或 A,AAAA")
    return sorted(selected)


def is_public_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value.strip())
    except ValueError:
        return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def is_public_ipv6(value):
    try:
        address = ipaddress.IPv6Address(value.strip())
    except ValueError:
        return False
    return address in IPV6_GLOBAL and not any(address in network for network in IPV6_BLOCKED)


def unreachable(error):
    current = error
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in FATAL_UNREACHABLE:
            return True
        current = getattr(current, "reason", None)
    text = str(error).lower()
    markers = (
        "network is unreachable",
        "network unreachable",
        "address family not supported",
        "address family for hostname not supported",
        "can't assign requested address",
        "cannot assign requested address",
    )
    return any(marker in text for marker in markers)


def request_json(url, method="GET", payload=None, headers=None, timeout=20):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, context=CLOUDFLARE_CTX, timeout=timeout) as response:
            body = response.read().decode()
            return response.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as error:
        raw = error.read().decode()
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw[:300]}
        return error.code, parsed


def public_address(sources, accept, timeout):
    errors = []
    for url in sources:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "cloudflare-ddns"})
            with urllib.request.urlopen(request, context=CLOUDFLARE_CTX, timeout=timeout) as response:
                body = response.read().decode().strip()
        except Exception as error:
            errors.append(f"{url}: {error}")
            if unreachable(error):
                break
            continue
        if accept(body):
            return str(ipaddress.ip_address(body.strip()))
        errors.append(f"{url}: 回應不是公網位址 ({body[:80]})")
    raise RuntimeError("；".join(errors))


def public_ipv4():
    try:
        return public_address(IPV4_SOURCES, is_public_ipv4, 10)
    except RuntimeError as error:
        raise RuntimeError(f"查不到公網 IPv4；{error}") from error


def public_ipv6():
    try:
        return public_address(IPV6_SOURCES, is_public_ipv6, 5)
    except RuntimeError as error:
        raise RuntimeError(f"查不到公網 IPv6；{error}") from error


class Cloudflare:
    """一個 zone 的紀錄。"""

    def __init__(self, token, zone_id, domain, names, ttl, dry_run, proxied=False):
        self.zone_id = zone_id
        self.domain = domain
        self.names = names
        # 橙雲紀錄的 TTL 由 Cloudflare 固定為自動（1）。拿別的值去比，每次核對都會白寫一次。
        self.ttl = 1 if proxied else ttl
        self.dry_run = dry_run
        self.proxied = proxied
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _call(self, path, method="GET", payload=None):
        status, body = request_json(
            "https://api.cloudflare.com/client/v4" + path,
            method,
            payload,
            self.headers,
        )
        if not body.get("success", status < 400):
            errors = body.get("errors") or body.get("raw") or body
            raise RuntimeError(f"Cloudflare {method} {path} 失敗 ({status}): {errors}")
        return body

    def resolve_zone(self):
        if self.zone_id:
            return
        query = urllib.parse.urlencode({"name": self.domain})
        zones = self._call(f"/zones?{query}").get("result") or []
        if not zones:
            raise RuntimeError(f"找不到 Cloudflare zone {self.domain}")
        self.zone_id = zones[0]["id"]

    def list_records(self):
        records = []
        page = 1
        while True:
            query = urllib.parse.urlencode({"per_page": 100, "page": page})
            body = self._call(f"/zones/{self.zone_id}/dns_records?{query}")
            records.extend(body.get("result") or [])
            info = body.get("result_info") or {}
            if page >= info.get("total_pages", 1):
                return records
            page += 1

    def sync(self, found, changes):
        """把每個名稱設成 found 的位址。變更逐筆加進 changes，中途失敗也不會遺漏已完成的。"""
        self.resolve_zone()
        records = self.list_records()
        for name in self.names:
            for kind, address in found.items():
                if address is None:
                    continue
                change = self.ensure_record(records, name, address, kind)
                if change:
                    changes.append(change)

    def _flags_match(self, record):
        return bool(record.get("proxied")) == self.proxied and record.get("ttl") == self.ttl

    def ensure_record(self, records, name, ip, record_type):
        owned = [record for record in records if record.get("name") == name]
        previous = None
        for record in owned:
            if record.get("type") == "CNAME":
                previous = record.get("content")
                self._delete(record)
                records.remove(record)
        matches = [record for record in owned if record.get("type") == record_type]
        if not matches:
            self._create(name, record_type, ip)
            return {"name": name, "type": record_type, "before": previous, "after": ip}

        # 優先保留位址已經正確的那筆，其次是代理與 TTL 也正確的。
        primary = max(
            matches,
            key=lambda record: (same_ip(record.get("content"), ip), self._flags_match(record)),
        )
        previous = primary.get("content")
        moved = not same_ip(previous, ip)
        if moved or not self._flags_match(primary):
            self._patch(primary, name, record_type, ip)
        else:
            log(f"{name} {record_type} 已是 {ip}")
        for extra in matches:
            if extra is not primary:
                self._delete(extra)
                records.remove(extra)
        if moved:
            return {"name": name, "type": record_type, "before": previous, "after": ip}
        return None

    def _payload(self, name, record_type, ip):
        return {
            "type": record_type,
            "name": name,
            "content": ip,
            "ttl": self.ttl,
            "proxied": self.proxied,
        }

    def _write(self, method, path, name, record_type, ip):
        try:
            self._call(path, method, self._payload(name, record_type, ip))
        except RuntimeError as error:
            if self.ttl == 1 or "ttl" not in str(error).lower():
                raise
            log("這個 zone 不接受指定的 TTL，改用 Cloudflare 自動 TTL")
            self.ttl = 1
            self._call(path, method, self._payload(name, record_type, ip))

    def _create(self, name, record_type, ip):
        log(f"新增 {name} {record_type} {ip}")
        if not self.dry_run:
            self._write("POST", f"/zones/{self.zone_id}/dns_records", name, record_type, ip)

    def _patch(self, record, name, record_type, ip):
        previous = record.get("content")
        if not same_ip(previous, ip):
            log(f"更新 {name} {record_type} {previous} -> {ip}")
        else:
            cloud = "橙雲" if self.proxied else "灰雲"
            log(f"更新 {name} {record_type} 為{cloud}，TTL {self.ttl}")
        if not self.dry_run:
            self._write(
                "PATCH",
                f"/zones/{self.zone_id}/dns_records/{record['id']}",
                name,
                record_type,
                ip,
            )

    def _delete(self, record):
        log(f"刪除 {record.get('name')} {record.get('type')} {record.get('content')}")
        if not self.dry_run:
            self._call(f"/zones/{self.zone_id}/dns_records/{record['id']}", "DELETE")


def lookup_family(family, record_type, func):
    try:
        address = func()
    except RuntimeError as error:
        log(f"{error}，{record_type} 紀錄維持原狀")
        return None
    log(f"目前公網 {family} {address}")
    return address


def addresses_match(found, applied):
    """查不到的位址族本來就不會寫入，所以不列入比較。"""
    return all(
        same_ip(applied.get(kind), address)
        for kind, address in found.items()
        if address is not None
    )


def announce(urls, found, changes, dry_run):
    if not changes:
        return
    title, body = notice_text(found.get("A"), found.get("AAAA"), changes)
    if dry_run:
        log(f"演練不會發送通知：{title} {body.replace(chr(10), '；')}")
        return
    try:
        send_notice(urls, title, body)
    except Exception as error:
        log(f"Apprise 通知失敗：{error}")


def sync_once(zones, urls, dry_run, types, state, recheck_seconds, status=None):
    families = {"A": ("IPv4", public_ipv4), "AAAA": ("IPv6", public_ipv6)}
    found = {}
    for kind in types:
        family, func = families[kind]
        found[kind] = lookup_family(family, kind, func)
    if not any(found.values()):
        raise RuntimeError(f"查不到公網 {' 或 '.join(families[kind][0] for kind in types)}")
    now = time.time()
    changes = []
    failures = []
    if (
        not dry_run
        and now - state["checked_at"] < recheck_seconds
        and addresses_match(found, state["applied"])
    ):
        log("位址沒有改變，本輪不查 Cloudflare")
    else:
        for zone in zones:
            try:
                zone.sync(found, changes)
            except Exception as error:
                failures.append(f"{zone.domain}：{error}")
        if failures:
            # 有的 zone 可能已經寫入，下一輪一定要重新核對。
            state["checked_at"] = 0.0
        elif not dry_run:
            state["applied"].update({kind: ip for kind, ip in found.items() if ip})
            state["checked_at"] = now
    if status:
        try:
            status.record(found, changes)
        except OSError as error:
            log(f"更換紀錄無法存檔：{error}")
    announce(urls, found, changes, dry_run)
    if failures:
        raise RuntimeError("；".join(failures))


def handle_stop(signum, _frame):
    global STOP
    STOP = True
    log(f"收到停止訊號 {signum}")


def main():
    from web.version import app_version

    log(f"版本 {app_version()}")
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    domain_list = domains(required("DOMAIN"))
    names_by_domain = record_names(os.environ.get("A_RECORDS", ""), domain_list)
    ids = zone_ids(os.environ.get("CLOUDFLARE_ZONE_ID", ""), len(domain_list))
    types = record_types(os.environ.get("RECORD_TYPES", ""))
    interval = env_int("INTERVAL_SECONDS", 30)
    recheck = env_int("RECHECK_SECONDS", 3600)
    dry_run = env_bool("DRY_RUN")
    proxied = env_bool("CF_PROXIED")
    urls = apprise_urls(os.environ.get("APPRISE_URLS", ""))
    token = required("CLOUDFLARE_API_TOKEN")
    ttl = env_int("DNS_TTL", 60)
    zones = [
        Cloudflare(token, zone_id, domain, names_by_domain[domain], ttl, dry_run, proxied)
        for domain, zone_id in zip(domain_list, ids)
    ]
    watched = [f"{zone.domain}（{', '.join(zone.names)}）" for zone in zones]
    log(
        f"開始監視 {'; '.join(watched)} 的 {' 與 '.join(types)}，每 {interval} 秒檢查一次"
        + ("，橙雲" if proxied else "，灰雲")
        + ("（演練，不會改 DNS）" if dry_run else "")
    )
    if urls:
        log(f"IP 改變時會經 Apprise 發送通知（{len(urls)} 個目的地）")
    else:
        log("未設定 APPRISE_URLS，IP 改變時不會發送通知")
    status = None
    if env_bool("WEB_UI"):
        from web.server import start
        from web.snapshot import Snapshot

        status = Snapshot(
            [{"domain": zone.domain, "names": zone.names} for zone in zones],
            types,
            proxied,
            dry_run,
            interval,
        )
        port = env_int("WEB_PORT", 8080)
        start(port, lambda: status.data)
        log(f"狀態頁 http://0.0.0.0:{port}")
    state = {"applied": {}, "checked_at": 0.0}
    while not STOP:
        started = time.time()
        try:
            sync_once(zones, urls, dry_run, types, state, recheck, status)
            with open("/tmp/healthy", "w", encoding="utf-8") as handle:
                handle.write(str(started))
        except Exception as error:
            log(f"這次檢查失敗，未更新的紀錄保持原狀：{error}")
            if status:
                status.fail()
        remaining = interval - (time.time() - started)
        while remaining > 0 and not STOP:
            time.sleep(min(1, remaining))
            remaining = interval - (time.time() - started)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
