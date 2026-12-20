#!/usr/bin/env python3
"""certbot manual hook for dns-01 via the HostAfrica DNS API.

  --manual-auth-hook    "python3 /hooks/hostafrica-dns.py auth"
  --manual-cleanup-hook "python3 /hooks/hostafrica-dns.py cleanup"

certbot provides CERTBOT_DOMAIN and CERTBOT_VALIDATION. The API token is read from
$HOSTAFRICA_TOKEN_FILE (default /run/secrets/hostafrica_token).

auth:    add the _acme-challenge TXT record, then wait until every authoritative
         nameserver of the zone serves it (Let's Encrypt asks them directly).
cleanup: delete the TXT record(s) carrying this validation value.

Record ids in this API are positional and renumber after a delete, so records are
always re-read and matched on name/type/content, never on a remembered id.
"""
import json, os, random, socket, struct, sys, time, urllib.error, urllib.request

API = "https://api.hostafrica.com"
TOKEN_FILE = os.environ.get("HOSTAFRICA_TOKEN_FILE", "/run/secrets/hostafrica_token")
TXT_TTL = 300
PROPAGATION_TIMEOUT = int(os.environ.get("HOSTAFRICA_PROPAGATION_TIMEOUT", "600"))


def log(msg):
    print(f"[hostafrica-dns] {msg}", flush=True)  # stdout: certbot labels stderr as "error output"


def api(endpoint, body):
    token = open(TOKEN_FILE).read().strip()
    req = urllib.request.Request(
        f"{API}/{endpoint}", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": "certbot-hostafrica-hook/1"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                out = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504) and attempt < 3:
                time.sleep(int(e.headers.get("Retry-After") or 15))
                continue
            raise SystemExit(f"{endpoint}: HTTP {e.code}: {e.read()[:300]!r}")
        if out.get("status") != "success":
            raise SystemExit(f"{endpoint}: {json.dumps(out)[:300]}")
        return out
    raise SystemExit(f"{endpoint}: gave up after retries")


def zone_for(fqdn):
    zones = api("dns/list-zones", {})["data"]["zones"]
    hits = [z for z in zones if fqdn == z["domain_name"] or fqdn.endswith("." + z["domain_name"])]
    if not hits:
        raise SystemExit(f"no HostAfrica zone covers {fqdn}")
    z = max(hits, key=lambda z: len(z["domain_name"]))
    base = {"domain_id": z["domain_id"], "domain_name": z["domain_name"]}
    if z.get("backend"):
        base["backend"] = z["backend"]
    return base


def records(base):
    body = {"domain_id": base["domain_id"]}
    if "backend" in base:
        body["backend"] = base["backend"]
    return api("dns/get-zone", body)["data"]["records"]


def record_name(fqdn, zone):
    rel = fqdn[: -len(zone)].rstrip(".")
    return "_acme-challenge" + (f".{rel}" if rel else "")


def txt_served(ns_ip, qname, value):
    """Non-recursive TXT query straight to an authoritative server."""
    qid = random.randint(0, 0xFFFF)
    packet = struct.pack(">HHHHHH", qid, 0, 1, 0, 0, 0)
    packet += b"".join(bytes([len(p)]) + p.encode() for p in qname.split(".")) + b"\0"
    packet += struct.pack(">HH", 16, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(3)
        try:
            s.sendto(packet, (ns_ip, 53))
            data, _ = s.recvfrom(4096)
        except OSError:
            return False
    return data[:2] == packet[:2] and value.encode() in data


def nameserver_ips(base):
    ips = set()
    for r in records(base):
        if r["type"] == "NS" and r["name"] == "@":
            try:
                ips |= {a[4][0] for a in socket.getaddrinfo(r["content"].rstrip("."), 53, socket.AF_INET)}
            except socket.gaierror:
                log(f"cannot resolve nameserver {r['content']}")
    if not ips:
        raise SystemExit("zone has no resolvable NS records")
    return sorted(ips)


def auth(fqdn, value):
    base = zone_for(fqdn)
    name = record_name(fqdn, base["domain_name"])
    qname = f"{name}.{base['domain_name']}"
    api("dns/add-record", {"record": {"name": name, "type": "TXT", "content": value, "ttl": TXT_TTL}, **base})
    log(f"added TXT {qname}")
    ns = nameserver_ips(base)
    deadline = time.time() + PROPAGATION_TIMEOUT
    while time.time() < deadline:
        pending = [ip for ip in ns if not txt_served(ip, qname, value)]
        if not pending:
            log(f"served by all {len(ns)} nameservers")
            time.sleep(5)
            return
        time.sleep(10)
    raise SystemExit(f"TXT not served by {pending} after {PROPAGATION_TIMEOUT}s")


def same_name(api_name, rel_name, zone):
    """The API returns names either relative ("www") or absolute ("x.zone.")."""
    n = api_name.rstrip(".")
    if n == zone:
        n = "@"
    elif n.endswith("." + zone):
        n = n[: -len(zone) - 1]
    return n == rel_name


def cleanup(fqdn, value):
    base = zone_for(fqdn)
    name = record_name(fqdn, base["domain_name"])
    removed = 0
    while True:
        rec = next((r for r in records(base) if r["type"] == "TXT"
                    and same_name(r["name"], name, base["domain_name"])
                    and r["content"].strip('"') == value), None)
        if not rec:
            break
        api("dns/delete-record", {"record": rec, **base})
        removed += 1
    log(f"removed {removed} TXT record(s) for {name}")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("auth", "cleanup"):
        raise SystemExit("usage: hostafrica-dns.py auth|cleanup")
    fqdn = os.environ["CERTBOT_DOMAIN"].lower().rstrip(".")
    if fqdn.startswith("*."):
        fqdn = fqdn[2:]
    (auth if mode == "auth" else cleanup)(fqdn, os.environ["CERTBOT_VALIDATION"])
