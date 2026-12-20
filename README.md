# scripts

Small operational scripts for a self-hosted homelab: monitoring, backups,
certificates and Docker stack housekeeping. Each one lives
in its own directory with an example crontab or systemd unit next to it.

Everything is plain Bash or stdlib-only Python 3, so there is nothing to
install beyond the tools each script calls (`docker`, `git`, `mariadb-dump`,
`sqlite3`, ...). Secrets never live in this repo: they come from `.env` files,
`chmod 600` token files or MySQL option files, all of which are git-ignored.

| Directory | What it does | Runs from |
|---|---|---|
| [`fibre-watch/`](fibre-watch/) | Emails fibre network outage/maintenance notices for your area, plus ISP status-page incidents | cron, every 5 min |
| [`homelab-sync/`](homelab-sync/) | Commits and pushes Docker compose files to a git repo, refusing anything that looks like a secret | cron, weekly |
| [`backups/`](backups/) | MariaDB + web root backups for websites, and a consistent Vaultwarden backup | cron, nightly |
| [`certbot-dns01/`](certbot-dns01/) | Let's Encrypt certificates via DNS-01 (HostAfrica DNS API) using certbot in Docker, for Traefik | systemd timer, daily |
| [`hostafrica-cli/`](hostafrica-cli/) | Tiny CLI for the HostAfrica API (list zones, show records, raw calls) | by hand |
| [`komodo-update/`](komodo-update/) | Pulls and restarts a Komodo Core or Periphery compose deployment | cron, weekly |

---

## fibre-watch

`fibre-watch/fibre_watch.py` polls two sources and sends one email per new event:

- **MetroFibre** outage and maintenance notices (via an RSS mirror of the
  partner mails), filtered by case-insensitive whole-word match on your
  suburbs/towns in `KEYWORDS`. "Restored" notices are tagged as such.
- **RocketNet** (ISP) Uptime Kuma status page: new or updated incidents,
  maintenance windows, and monitors that stay down for `MONITOR_DOWN_CHECKS`
  consecutive runs (with a matching "back up" email).

It keeps state in `/var/lib/fibre-watch/state.json` (or `$STATE_DIRECTORY`),
seeds silently on first run, emails once if a source has been unreadable for
`SOURCE_FAIL_ALERT_HOURS`, and does not save state when sending mail fails,
so nothing is lost.

```sh
sudo install -d -m 755 /opt/fibre-watch /var/lib/fibre-watch
sudo install -m 755 fibre_watch.py /opt/fibre-watch/
sudo install -m 600 .env.example /opt/fibre-watch/.env   # then edit KEYWORDS + SMTP_*
sudo python3 /opt/fibre-watch/fibre_watch.py --test-email
sudo python3 /opt/fibre-watch/fibre_watch.py --show-matches --dry-run
```

Options: `--dry-run`, `--test-email`, `--show-matches`, `--env PATH`, `--state PATH`.
See [`.env.example`](fibre-watch/.env.example) for every setting and
[`crontab.txt`](fibre-watch/crontab.txt) for the cron line (uses `flock` and logs
to the journal with tag `fibre-watch`).

## homelab-sync

`homelab-sync/homelab-sync` keeps a git repo of your Docker stack definitions
up to date. The repo is rooted at `/opt` (override with `HOMELAB_SYNC_REPO`)
and its `.gitignore` decides what is tracked; the intent is only
`stacks/*/compose.yaml` (plus `komodo/mongo.compose.yaml`), never `.env` files
or app data.

Each run it:

1. stages changes under `stacks/` and `komodo/`, failing early on unreadable compose files;
2. scans the added lines for literal passwords, tokens, API keys, credentials in
   URLs and private keys, and aborts without committing if it finds any (values
   should be `${VAR}` references into `.env`);
3. commits with a per-stack message (`chore(stacks): add x; update y, z`);
4. rebases onto the remote branch and pushes.

```sh
homelab-sync --dry-run   # show the commit it would make
```

Setup notes and the cron line are in [`homelab-sync/crontab.txt`](homelab-sync/crontab.txt).

## backups

- **`site-backup.sh <site> <web-root> [uploads-dir]`** dumps the `<site>db`
  MariaDB database (`--single-transaction`) and tars the web root, optionally
  excluding a large uploads directory that is backed up some other way.
  It checks free disk space first, sanity-checks the dump size, verifies both
  archives with `gzip -t`, and only prunes old backups (keeps 3 DB dumps and
  1 web root archive) after the new ones are in place. The tar runs at 30% CPU.
  Credentials come from `/etc/backup-db/<site>.cnf`, never the command line.
- **`vaultwarden-backup.sh`** takes a live-safe SQLite `.backup` of a
  Vaultwarden data directory (`$VAULTWARDEN_DATA`, default
  `/opt/stacks/vaultwarden/data`), runs `PRAGMA integrity_check`, adds the RSA
  key, attachments and sends, and keeps the last 3 archives.

Both write to `/var/www-backups` (group `backups`, mode 640) so a single
offsite job can pull everything, and log to `/var/log/backup-*.log`.
See [`backups/crontab.txt`](backups/crontab.txt).

## certbot-dns01

Wildcard-capable Let's Encrypt certificates for a Traefik stack, using DNS-01
against the HostAfrica DNS API with certbot running in Docker.

- `certbot.sh` lives in the Traefik stack directory, mounts `./certs` as
  `/etc/letsencrypt` and `./hooks` read-only, and passes the API token from
  `/etc/hostafrica/token`. On `certonly` it adds the hook arguments for you.
  Traefik is restarted only if a certificate was actually issued or renewed.
- `hooks/hostafrica-dns.py` is the certbot manual auth/cleanup hook. It adds
  the `_acme-challenge` TXT record, then queries every authoritative nameserver
  directly until all of them serve it, so validation does not race DNS
  propagation. Cleanup re-reads the zone and deletes by name and content,
  because the API's record ids are positional.
- `certbot-renew.service` / `.timer` run `certbot.sh renew --quiet` daily
  (03:30 plus up to 2h random delay).

```sh
./certbot.sh certonly --cert-name example -d example.com -d '*.example.com'
sudo cp certbot-renew.{service,timer} /etc/systemd/system/
sudo systemctl enable --now certbot-renew.timer
```

Adjust the `ExecStart` path in the service to wherever your Traefik stack lives.

## hostafrica-cli

`hostafrica-cli/hostafrica` is a minimal client for `api.hostafrica.com`,
handy for setting up the DNS hook above. It reads a bearer token from
`$HOSTAFRICA_TOKEN_FILE` (default `~/.config/hostafrica/token`), refuses to
run if that file is group/world-readable, and never prints the token.

```sh
hostafrica zones                       # list DNS zones and their ids
hostafrica records example.com         # dump a zone's records
hostafrica call dns/list-zones '{}'    # raw POST to any endpoint
```

## komodo-update

`komodo-update/komodo-update` runs `docker compose pull`, `up -d` and
`docker image prune -f` in `$KOMODO_DIR` (default `/opt/komodo`). With no
arguments it updates a Periphery agent from `./compose.yaml`; pass a compose
file and env file for Core, e.g. `komodo-update mongo.compose.yaml compose.env`.
See [`komodo-update/crontab.txt`](komodo-update/crontab.txt).

## Conventions

- Scripts use `set -euo pipefail` (Bash) or exit non-zero on error (Python), and
  write logs to stdout/stderr so cron or systemd decides where they go.
- Anything that holds credentials is `chmod 600` and outside the repo.
- Crontab files are snippets to paste into `sudo crontab -e`, not installed automatically.
