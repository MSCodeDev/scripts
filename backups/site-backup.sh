#!/bin/bash
# site-backup: dump a site's MariaDB database and tar its web root, with retention.
# Usage: site-backup.sh <site> <web-root> [uploads-dir-to-exclude]
#   e.g. site-backup.sh mysite /var/www/mysite web/wp-content/uploads
# The database is named "<site>db". DB credentials come from /etc/backup-db/<site>.cnf (root, 600); nothing secret is passed on the command line.
set -euo pipefail
umask 027

SITE=$1
WEBROOT=$2
EXCLUDE_UPLOADS=${3:-}
DB="${SITE}db"
BACKUP_DIR=/var/www-backups
LOG=/var/log/backup-$SITE.log
KEEP_DB=3
KEEP_WWW=1
MIN_FREE_KB=$((5 * 1024 * 1024))   # abort if less than 5 GB would be free
TS=$(date +%Y-%m-%d-%H-%M-%S)

exec >>"$LOG" 2>&1
echo "=== $(date -Is) backup $SITE start"

install -d -m 750 -o root -g backups "$BACKUP_DIR"

# upper bound for the new tarball: uncompressed size of what will be archived (uploads excluded)
du_args=(); [ -n "$EXCLUDE_UPLOADS" ] && du_args=(--exclude="$(basename "$EXCLUDE_UPLOADS")")
need_kb=$(du -sk "${du_args[@]}" "$WEBROOT" | cut -f1)
free_kb=$(df --output=avail -k "$BACKUP_DIR" | tail -1)
if [ $((free_kb - need_kb)) -lt "$MIN_FREE_KB" ]; then
  echo "ABORT: not enough free disk ($((free_kb/1024)) MB free, need >5 GB after backup)"
  exit 1
fi

# --- database ---
tmp=$(mktemp "$BACKUP_DIR/.$SITE-db.XXXXXX")
trap 'rm -f "$tmp" "${tmp_www:-}"' EXIT
mariadb-dump --defaults-extra-file=/etc/backup-db/$SITE.cnf --single-transaction --quick "$DB" | gzip > "$tmp"
# pipefail catches a failing dump; also sanity check the size (an empty gzip is 20 bytes)
[ "$(stat -c %s "$tmp")" -gt 1024 ] || { echo "ABORT: dump suspiciously small"; exit 1; }
gzip -t "$tmp"
mv "$tmp" "$BACKUP_DIR/$SITE-db-$TS.sql.gz"
chgrp backups "$BACKUP_DIR/$SITE-db-$TS.sql.gz"; chmod 640 "$BACKUP_DIR/$SITE-db-$TS.sql.gz"

# --- code + config (uploads, if excluded, are expected to be backed up separately) ---
tmp_www=$(mktemp "$BACKUP_DIR/.$SITE-www.XXXXXX")
excl=()
[ -n "$EXCLUDE_UPLOADS" ] && excl=(--exclude="./$EXCLUDE_UPLOADS")
systemd-run --scope -q -p CPUQuota=30% \
  tar -zcf "$tmp_www" -C "$WEBROOT" "${excl[@]}" .
gzip -t "$tmp_www"
mv "$tmp_www" "$BACKUP_DIR/$SITE-www-$TS.tar.gz"
chgrp backups "$BACKUP_DIR/$SITE-www-$TS.tar.gz"; chmod 640 "$BACKUP_DIR/$SITE-www-$TS.tar.gz"

# --- retention: only after the new files are in place ---
ls -1t "$BACKUP_DIR"/$SITE-db-*.sql.gz   2>/dev/null | tail -n +$((KEEP_DB + 1))  | xargs -r rm -f --
ls -1t "$BACKUP_DIR"/$SITE-www-*.tar.gz  2>/dev/null | tail -n +$((KEEP_WWW + 1)) | xargs -r rm -f --

echo "=== $(date -Is) backup $SITE ok"
