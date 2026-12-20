#!/bin/bash
# Consistent Vaultwarden backup (SQLite .backup, safe while the container is running).
# Output goes to /var/www-backups next to the site backups, so one offsite pull covers both.
set -euo pipefail
umask 027

SRC=${VAULTWARDEN_DATA:-/opt/stacks/vaultwarden/data}
BK=/var/www-backups
LOG=/var/log/backup-vaultwarden.log
KEEP=3
TS=$(date +%Y-%m-%d-%H-%M-%S)

exec >>"$LOG" 2>&1
echo "=== $(date -Is) backup vaultwarden start"

work=$(mktemp -d "$BK/.vw.XXXXXX")
trap 'rm -rf "$work" "$BK/.vaultwarden.tmp"' EXIT

sqlite3 "$SRC/db.sqlite3" ".backup '$work/db.sqlite3'"
[ "$(sqlite3 "$work/db.sqlite3" 'PRAGMA integrity_check;')" = "ok" ] || { echo "ABORT: integrity_check failed"; exit 1; }

cp -a "$SRC/rsa_key.pem" "$work/"
for d in attachments sends; do [ -d "$SRC/$d" ] && cp -a "$SRC/$d" "$work/"; done

tar -czf "$BK/.vaultwarden.tmp" -C "$work" .
gzip -t "$BK/.vaultwarden.tmp"
mv "$BK/.vaultwarden.tmp" "$BK/vaultwarden-data-$TS.tar.gz"
chgrp backups "$BK/vaultwarden-data-$TS.tar.gz"; chmod 640 "$BK/vaultwarden-data-$TS.tar.gz"

ls -1t "$BK"/vaultwarden-data-*.tar.gz | tail -n +$((KEEP + 1)) | xargs -r rm -f --
echo "=== $(date -Is) backup vaultwarden ok"
