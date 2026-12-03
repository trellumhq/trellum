#!/usr/bin/env bash
# Called by demo.sh only after explicit --chat-review --dev-login.
set -euo pipefail
[ "${DEV_LOGIN}" = 1 ] || die '--chat-review requires --dev-login (local/LAN only).'
case "$PROJECT" in
  trellum-chat314-review) review_user=chat314; review_db=trellum_chat314_review; review_port=8157 ;;
  trellum-chat315-review) review_user=chat315; review_db=trellum_chat315_review; review_port=8159 ;;
  *) die 'Choose TRELLUM_DEMO_PROJECT=trellum-chat314-review or trellum-chat315-review.' ;;
esac
export TRELLUM_PORT="${TRELLUM_PORT:-$review_port}"
if [ "$PROJECT" = trellum-chat315-review ] && { [ "$TRELLUM_PORT" = 8157 ] || [ "$TRELLUM_PORT" = 8158 ]; }; then
  die 'Use a separate port for this simulation; 8157 and 8158 belong to other review profiles.'
fi
export TRELLUM_BIND_ADDRESS="${TRELLUM_BIND_ADDRESS:-127.0.0.1}"
export TRELLUM_DEMO_PROJECT="$PROJECT"
export TRELLUM_DEMO_ENV_FILE="$(pwd)/$ENV_FILE"
# Validate binding before creating anything. No wildcard or public address.
python_bin="${TRELLUM_DEMO_PYTHON:-python3}"
"$python_bin" - "$TRELLUM_BIND_ADDRESS" <<'PY'
import ipaddress, sys
ip = ipaddress.ip_address(sys.argv[1])
assert ip.version == 4 and (ip.is_loopback or any(ip in ipaddress.ip_network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))), 'Private IPv4 or loopback binding required'
PY
review_compose() { docker compose -p "$PROJECT" -f scripts/demo/compose.chat-review.yml "$@"; }
for arg in "$@"; do
  if [ "$arg" = --down ]; then
    review_compose down -v
    exit 0
  fi
done
if [ ! -e "$ENV_FILE" ]; then
  umask 077
  "$python_bin" - "$ENV_FILE" "$TRELLUM_BIND_ADDRESS" "$TRELLUM_PORT" "$PROJECT" "$review_user" "$review_db" <<'PY'
import base64, os, secrets, sys
path, bind, port, project, user, db = sys.argv[1:]
pw = secrets.token_urlsafe(24)
values = dict(SESSION_SECRET_KEY=secrets.token_urlsafe(50), SECRET_ENCRYPTION_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
 POSTGRES_PASSWORD=pw, POSTGRES_USER=user, POSTGRES_DB=db,
 DATABASE_URL=f'postgres://{user}:{pw}@db:5432/{db}',
 TRELLUM_CHAT_REVIEW=project, TRELLUM_DEMO_PROJECT=project,
 TRELLUM_BIND_ADDRESS=bind, TRELLUM_PORT=port, PORTAL_BASE_URL=f'http://{bind}:{port}',
 ALLOWED_HOSTS=f'{bind},127.0.0.1,localhost', TRELLUM_DATA_DIR='/data', TRELLUM_SSO_DOMAIN_VERIFICATION='false')
with open(path, 'x') as f:
    f.write(''.join(f'{k}={v}\n' for k,v in values.items()))
PY
fi
# Reusing a saved environment must not silently change URLs or host policy.
"$python_bin" - "$ENV_FILE" "$TRELLUM_BIND_ADDRESS" "$TRELLUM_PORT" "$PROJECT" "$review_db" <<'PYREVIEW'
import os, stat, sys
path, bind, port, project, db = sys.argv[1:]
assert stat.S_IMODE(os.stat(path).st_mode) & 0o077 == 0, 'Review environment must be private (0600).'
values = dict(line.rstrip().split('=', 1) for line in open(path) if '=' in line and not line.startswith('#'))
assert values['TRELLUM_BIND_ADDRESS'] == bind and values['TRELLUM_PORT'] == port, 'Reuse the original review binding/port, or reset this disposable profile first.'
assert values['TRELLUM_CHAT_REVIEW'] == values['TRELLUM_DEMO_PROJECT'] == project
assert values['POSTGRES_DB'] == db
PYREVIEW
# Never print resolved secrets. Inspect only security-relevant configuration.
review_compose config --format json | "$python_bin" -c '
import json,sys
c=json.load(sys.stdin)
assert set(c["services"]) == {"db","migrate","web","review-worker"}
assert c["networks"]["review"]["internal"]
assert c["networks"]["ingress"]["driver_opts"]["com.docker.network.bridge.enable_ip_masquerade"] == "false"
assert set(c["services"]["review-worker"]["networks"]) == {"review"}
assert set(c["services"]["db"]["networks"]) == {"review"}
for name,s in c["services"].items():
 assert not s.get("privileged") and not s.get("network_mode")
 assert all(v["type"] == "volume" for v in s.get("volumes",[]))
 for p in s.get("ports",[]):
  assert p["host_ip"] not in ("0.0.0.0","::","")
print("Resolved review topology: isolated service network and web ingress without outbound masquerading, named volumes, explicit private binding; no sockets or host mounts.")'
review_compose build web
review_compose up -d --wait db migrate web
review_compose exec -T web python manage.py chat_review seed
review_compose up -d review-worker
BASE="http://${TRELLUM_BIND_ADDRESS}:${TRELLUM_PORT}"
printf '\nSynthetic Chat review ready (fixed scenarios, no model/code/GitHub execution).\n'
printf 'admin     %s/dev-login/?as=superuser\nmember    %s/dev-login/?as=developer:demo/demo\nviewer    %s/dev-login/?as=viewer:demo/demo\n' "$BASE" "$BASE" "$BASE"
printf 'Chat      %s/s/demo/demo/chat\n' "$BASE"
printf 'Destroy only this review: TRELLUM_DEMO_PROJECT=%s ./scripts/demo.sh --down --chat-review --dev-login\n' "$PROJECT"
