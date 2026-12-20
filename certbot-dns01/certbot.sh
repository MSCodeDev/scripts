#!/usr/bin/env bash
# Run certbot (Docker) against ./certs with the HostAfrica dns-01 hook.
# Restarts Traefik only when a certificate was actually issued or renewed.
#   ./certbot.sh renew
#   ./certbot.sh certonly --cert-name NAME -d DOMAIN ...   (hooks are added automatically)
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

IMAGE=certbot/certbot:v5.10.0
TOKEN=/etc/hostafrica/token

HOOK_ARGS=()
if [[ "${1:-}" == "certonly" ]]; then
  HOOK_ARGS=(--manual --preferred-challenges dns
    --manual-auth-hook "python3 /hooks/hostafrica-dns.py auth"
    --manual-cleanup-hook "python3 /hooks/hostafrica-dns.py cleanup"
    --deploy-hook "touch /etc/letsencrypt/.renewed"
    --non-interactive --agree-tos --key-type ecdsa)
fi

docker run --rm \
  -v "$PWD/certs:/etc/letsencrypt" \
  -v "$PWD/hooks:/hooks:ro" \
  -v "$TOKEN:/run/secrets/hostafrica_token:ro" \
  "$IMAGE" "$@" "${HOOK_ARGS[@]}"

if [[ -e certs/.renewed ]]; then
  rm -f certs/.renewed
  docker compose restart traefik
  echo "certificate changed: traefik restarted"
fi
