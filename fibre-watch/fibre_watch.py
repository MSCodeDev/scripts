#!/usr/bin/env python3
"""fibre-watch: email alerts for MetroFibre outages/maintenance in my area and
RocketNet (ISP) incidents. Stdlib only; designed to run from cron.

Settings come from a .env file (default: .env next to this script). Every key
is optional except the SMTP_* credentials; see .env.example for the full list.

Sources
  * MetroFibre notices + maintenance, via RocketNet's FreshRSS mirror of the
    MetroFibre partner mails (metrofibre.co.za itself is behind a Cloudflare
    bot block, so scraping it directly isn't reliable).
  * RocketNet Uptime Kuma status page JSON (incidents, maintenance, monitors).

Usage
  fibre_watch.py                 normal run (first run seeds state silently)
  fibre_watch.py --dry-run       print what would be emailed, don't save state
  fibre_watch.py --test-email    send a test message and exit
  fibre_watch.py --show-matches  list every current feed item matching the keywords
"""
import argparse
import email.message
import email.utils
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

UA = "fibre-watch/1.0 (+status monitor)"

DEFAULTS = {
    "watch": {
        "keywords": "",  # required: suburbs/towns/regions to match, e.g. "Suburb, City, Province"
        "metrofibre_feeds": (
            "MetroFibre outage|https://rss.rocketnet.co.za/i/?a=rss&get=f_12&nb=100\n"
            "MetroFibre maintenance|https://rss.rocketnet.co.za/i/?a=rss&get=f_15&nb=100"
        ),
        "rocketnet_slug_url": "https://status.rocketnet.co.za/api/status-page/rocketnet",
        "rocketnet_heartbeat_url": "https://status.rocketnet.co.za/api/status-page/heartbeat/rocketnet",
        "rocketnet_page": "https://status.rocketnet.co.za/status/rocketnet",
        # Openserve/MTN aren't my FNO; speedtest servers aren't my problem.
        "rocketnet_ignore_groups": "Home Fibre Services, Speedtest Servers",
        "monitor_down_checks": "2",
        "source_fail_alert_hours": "6",
    },
    "smtp": {
        "host": "",
        "port": "465",
        "username": "",
        "password": "",
        "from_addr": "",
        "from_name": "Fibre Watch",
        "to_addr": "",
    },
}


def log(*a):
    print(*a, flush=True)


def env_key(section, key):
    """watch.keywords -> KEYWORDS, smtp.host -> SMTP_HOST"""
    return key.upper() if section == "watch" else f"{section.upper()}_{key.upper()}"


def parse_env_file(path):
    """Minimal .env parser: KEY=value, optional `export`, # comments,
    single/double quoted values (quotes stripped, no escapes or expansion)."""
    out = {}
    with open(path) as f:
        for n, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                raise ValueError(f"{path}:{n}: expected KEY=value")
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            else:
                v = re.split(r"\s+#", v, maxsplit=1)[0].rstrip()
            out[k] = v
    return out


def load_config(path):
    env = parse_env_file(path) if path and os.path.exists(path) else {}
    known = {env_key(s, k) for s, keys in DEFAULTS.items() for k in keys}
    for k in env.keys() - known:
        log(f"warning: unknown key {k} in {path}")
    return {s: {k: env.get(env_key(s, k), d) for k, d in keys.items()} for s, keys in DEFAULTS.items()}


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def strip_html(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def first_mail_only(text):
    """Restored notices quote the original mail; keep only the new part."""
    return re.split(r"\bFrom: Metrofibre Communications\b", text, maxsplit=1)[0].strip()


# ---------------------------------------------------------------- MetroFibre
def check_metrofibre(cfg, state, alerts, show_all=False):
    kw = [k.strip() for k in cfg["watch"]["keywords"].split(",") if k.strip()]
    if not kw:
        raise RuntimeError("KEYWORDS is not configured (set it in .env)")
    pat = re.compile(r"\b(" + "|".join(re.escape(k) for k in kw) + r")\b", re.I)
    seen = state.setdefault("seen_guids", [])
    seen_set = set(seen)
    # "label|url" pairs, separated by newlines or ";" (a .env value is one line)
    for line in filter(None, (x.strip() for x in re.split(r"[;\n]", cfg["watch"]["metrofibre_feeds"]))):
        label, url = line.split("|", 1)
        label = label.strip()
        root = ET.fromstring(fetch(url.strip()))
        items = list(root.iter("item"))
        if not items:
            raise RuntimeError(f"{label}: feed returned no items")
        for it in items:
            guid = (it.findtext("guid") or it.findtext("link") or it.findtext("title")).strip()
            title = (it.findtext("title") or "").strip()
            body = first_mail_only(strip_html(it.findtext("description") or ""))
            hits = sorted({m.group(1).title() for m in pat.finditer(title + "\n" + body)})
            if show_all and hits:
                log(f"[{label}] {it.findtext('pubDate')} | {title} | matched: {', '.join(hits)}")
            key = f"mf:{guid}"
            if key in seen_set:
                continue
            seen.append(key)
            seen_set.add(key)
            if not hits:
                continue
            restored = title.lower().startswith("(restored)")
            tag = "RESTORED" if restored else ("MAINTENANCE" if "maintenance" in label.lower() else "OUTAGE")
            alerts.append({
                "subject": f"[MetroFibre {tag}] {title}",
                "body": (
                    f"{title}\n"
                    f"Published: {it.findtext('pubDate')}\n"
                    f"Matched: {', '.join(hits)}\n"
                    f"Source: {label}\n\n"
                    f"{body[:4000]}\n\n"
                    f"Original: {it.findtext('link')}\n"
                    f"MetroFibre status: https://metrofibre.co.za/network-status/\n"
                ),
            })
    del seen[:-2000]  # bound the state file


# ----------------------------------------------------------------- RocketNet
def check_rocketnet(cfg, state, alerts):
    w = cfg["watch"]
    page = w["rocketnet_page"]
    j = json.loads(fetch(w["rocketnet_slug_url"]))
    rn = state.setdefault("rocketnet", {"incidents": {}, "maint": {}, "down": {}, "alerted": []})

    for inc in j.get("incidents") or []:
        iid = str(inc.get("id"))
        stamp = inc.get("lastUpdatedDate") or inc.get("createdDate") or ""
        if rn["incidents"].get(iid) == stamp:
            continue
        verb = "updated" if iid in rn["incidents"] else "new"
        rn["incidents"][iid] = stamp
        alerts.append({
            "subject": f"[RocketNet INCIDENT] {inc.get('title', 'Incident')}",
            "body": f"RocketNet posted a {verb} incident ({inc.get('style', '')}):\n\n"
                    f"{inc.get('title', '')}\n\n{inc.get('content', '')}\n\n{page}\n",
        })

    for m in j.get("maintenanceList") or []:
        mid = str(m.get("id"))
        stamp = f"{m.get('status')}|{m.get('title')}"
        if rn["maint"].get(mid) == stamp:
            continue
        rn["maint"][mid] = stamp
        alerts.append({
            "subject": f"[RocketNet MAINTENANCE] {m.get('title', 'Maintenance')} ({m.get('status', '')})",
            "body": f"{m.get('title', '')}\nStatus: {m.get('status', '')}\n\n"
                    f"{m.get('description', '')}\n\n{json.dumps(m.get('timeslotList', ''), indent=1)}\n\n{page}\n",
        })

    ignore = {g.strip().lower() for g in w["rocketnet_ignore_groups"].split(",")}
    names = {}
    for g in j.get("publicGroupList") or []:
        if g["name"].strip().lower() in ignore:
            continue
        for m in g["monitorList"]:
            tags = "/".join(t["name"] for t in m.get("tags", []))
            names[str(m["id"])] = f"{m['name']} ({tags})" if tags else m["name"]

    hb = json.loads(fetch(w["rocketnet_heartbeat_url"]))["heartbeatList"]
    need = int(w["monitor_down_checks"])
    for mid, name in names.items():
        beats = hb.get(mid) or []
        if not beats:
            continue
        last = beats[-1]
        down = last.get("status") == 0  # 0 down, 1 up, 2 pending, 3 maintenance
        if down:
            rn["down"][mid] = rn["down"].get(mid, 0) + 1
            if rn["down"][mid] == need and mid not in rn["alerted"]:
                rn["alerted"].append(mid)
                alerts.append({
                    "subject": f"[RocketNet DOWN] {name}",
                    "body": f"{name} has been down for {need} consecutive checks.\n"
                            f"Last heartbeat {last.get('time')} UTC: {last.get('msg') or '(no message)'}\n\n{page}\n",
                })
        else:
            rn["down"].pop(mid, None)
            if mid in rn["alerted"] and last.get("status") == 1:
                rn["alerted"].remove(mid)
                alerts.append({
                    "subject": f"[RocketNet UP] {name}",
                    "body": f"{name} is back up as of {last.get('time')} UTC.\n\n{page}\n",
                })


# ---------------------------------------------------------------- plumbing
def send(cfg, subject, body, dry_run):
    s = cfg["smtp"]
    if dry_run:
        log(f"--- would email: {subject}\n{body}")
        return
    for k in ("host", "username", "password", "to_addr"):
        if not s[k]:
            raise RuntimeError(f"smtp.{k} is not configured")
    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = email.utils.formataddr((s["from_name"], s["from_addr"] or s["username"]))
    msg["To"] = s["to_addr"]
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain="fibre-watch")
    msg.set_content(body)
    port = int(s["port"])
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(s["host"], port, context=ctx, timeout=30) as c:
            c.login(s["username"], s["password"])
            c.send_message(msg)
    else:
        with smtplib.SMTP(s["host"], port, timeout=30) as c:
            c.starttls(context=ctx)
            c.login(s["username"], s["password"])
            c.send_message(msg)
    log(f"emailed: {subject}")


def run_source(name, fn, cfg, state, alerts):
    """Run one source; alert once if it keeps failing for too long."""
    health = state.setdefault("health", {}).setdefault(name, {"fail_since": None, "alerted": False})
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - any failure counts as "source broken"
        log(f"{name}: ERROR {type(e).__name__}: {e}")
        now = time.time()
        health["fail_since"] = health["fail_since"] or now
        limit = float(cfg["watch"]["source_fail_alert_hours"]) * 3600
        if not health["alerted"] and now - health["fail_since"] >= limit:
            health["alerted"] = True
            alerts.append({
                "subject": f"[fibre-watch] {name} source failing",
                "body": f"fibre-watch has failed to read {name} for over "
                        f"{cfg['watch']['source_fail_alert_hours']}h.\nLast error: {type(e).__name__}: {e}\n"
                        f"Alerts from this source are NOT being delivered until it recovers.\n",
            })
        return False
    if health["alerted"]:
        alerts.append({"subject": f"[fibre-watch] {name} source recovered",
                       "body": f"fibre-watch can read {name} again.\n"})
    health["fail_since"], health["alerted"] = None, False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=os.path.join(os.path.dirname(os.path.realpath(__file__)), ".env"),
                    help="path to the .env file (default: .env next to this script)")
    ap.add_argument("--state", default=os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/fibre-watch"), "state.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-email", action="store_true")
    ap.add_argument("--show-matches", action="store_true")
    a = ap.parse_args()
    cfg = load_config(a.env)

    if a.test_email:
        send(cfg, "[fibre-watch] test email",
             "If you can read this, fibre-watch can send mail.\n"
             f"Keywords: {cfg['watch']['keywords']}\n", a.dry_run)
        return 0

    try:
        with open(a.state) as f:
            state = json.load(f)
        first_run = False
    except FileNotFoundError:
        state, first_run = {}, True

    alerts = []
    run_source("MetroFibre feed", lambda: check_metrofibre(cfg, state, alerts, a.show_matches), cfg, state, alerts)
    run_source("RocketNet status", lambda: check_rocketnet(cfg, state, alerts), cfg, state, alerts)

    if first_run and not a.dry_run:
        log(f"first run: seeded state, suppressed {len(alerts)} alert(s) for existing items")
        alerts = []

    failed = 0
    for al in alerts:
        try:
            send(cfg, al["subject"], al["body"], a.dry_run)
        except Exception as e:  # noqa: BLE001
            failed += 1
            log(f"send failed for {al['subject']!r}: {type(e).__name__}: {e}")

    if failed:
        # Don't mark anything as seen if mail is broken: retry everything next run.
        log(f"{failed} email(s) failed; state not saved so they retry next run")
        return 1
    if not a.dry_run:
        tmp = a.state + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, a.state)
    log(f"ok: {len(alerts)} alert(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
