#!/usr/bin/env bash
# Explicit opt-in. Startup performs no model calls and never accepts an API key.
set -euo pipefail
[ "${DEV_LOGIN}" = 1 ] || die '--chat-live-review requires --dev-login and loopback-only access.'
[ "$PROJECT" = trellum-chat315-live-review ] || die 'Set TRELLUM_DEMO_PROJECT=trellum-chat315-live-review.'
export TRELLUM_PORT="${TRELLUM_PORT:-8158}"
export TRELLUM_BIND_ADDRESS="${TRELLUM_BIND_ADDRESS:-127.0.0.1}"
[ "$TRELLUM_BIND_ADDRESS" = 127.0.0.1 ] || die 'Live review requires 127.0.0.1. Never expose funded-key development login on LAN.'
[ "$TRELLUM_PORT" != 8157 ] || die 'Port 8157 is reserved for the separate synthetic review.'
[[ "$TRELLUM_PORT" =~ ^[0-9]{4,5}$ ]] && (( TRELLUM_PORT >= 1024 && TRELLUM_PORT <= 65535 )) || die 'Choose a non-privileged port.'
export TRELLUM_DEMO_PROJECT="$PROJECT"
export TRELLUM_DEMO_ENV_FILE="$(pwd)/$ENV_FILE"
python_bin="${TRELLUM_DEMO_PYTHON:-python3}"
live_compose() { docker compose --env-file "$ENV_FILE" -p "$PROJECT" -f scripts/demo/compose.chat-live-review.yml "$@"; }
for arg in "$@"; do
  if [ "$arg" = --down ]; then
    [ -f "$ENV_FILE" ] || die 'Start the dedicated profile before teardown.'
    live_compose down -v
    exit 0
  fi
done
if [ ! -e "$ENV_FILE" ]; then
  umask 077
  "$python_bin" - "$ENV_FILE" "$TRELLUM_PORT" <<'PY'
import base64, os, secrets, sys
path, port = sys.argv[1:]
pw = secrets.token_urlsafe(24)
values = dict(SESSION_SECRET_KEY=secrets.token_urlsafe(50), SECRET_ENCRYPTION_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
 POSTGRES_PASSWORD=pw, POSTGRES_USER='chat315', POSTGRES_DB='trellum_chat315_live_review',
 DATABASE_URL=f'postgres://chat315:{pw}@db:5432/trellum_chat315_live_review',
 TRELLUM_CHAT_LIVE_REVIEW='trellum-chat315-live-review', TRELLUM_DEMO_PROJECT='trellum-chat315-live-review',
 TRELLUM_BIND_ADDRESS='127.0.0.1', TRELLUM_PORT=port, PORTAL_BASE_URL=f'http://127.0.0.1:{port}',
 ALLOWED_HOSTS='127.0.0.1,localhost', TRELLUM_DATA_DIR='/data', TRELLUM_SSO_DOMAIN_VERIFICATION='false',
 GUNICORN_WORKERS='1', GUNICORN_THREADS='4')
with open(path, 'x') as f:
    f.write(''.join(f'{k}={v}\n' for k,v in values.items()))
PY
fi
"$python_bin" - "$ENV_FILE" "$TRELLUM_PORT" <<'PY'
import os, stat, sys
path, port = sys.argv[1:]
assert stat.S_IMODE(os.stat(path).st_mode) & 0o077 == 0, 'Review environment must be private (0600).'
values = dict(line.rstrip().split('=', 1) for line in open(path) if '=' in line and not line.startswith('#'))
assert values['TRELLUM_BIND_ADDRESS'] == '127.0.0.1' and values['TRELLUM_PORT'] == port
assert values['TRELLUM_CHAT_LIVE_REVIEW'] == values['TRELLUM_DEMO_PROJECT'] == 'trellum-chat315-live-review'
assert values['POSTGRES_DB'] == 'trellum_chat315_live_review'
assert not any(name in values for name in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN'))
PY
# Never print resolved environment values; inspect only the service topology.
live_compose config --format json | "$python_bin" -c '
import json,sys
c=json.load(sys.stdin)
assert set(c["services"]) == {"db","migrate","web","model-egress","worker","warehouse"}
assert c["networks"]["review"]["internal"]
assert c["networks"]["ingress"]["driver_opts"]["com.docker.network.bridge.enable_ip_masquerade"] == "false"
assert set(c["services"]["model-egress"]["networks"]) == {"review","model-outbound"}
assert set(c["services"]["db"]["networks"]) == {"review"}
assert set(c["services"]["worker"]["networks"]) == {"review"}
assert c["services"]["warehouse"].get("network_mode") == "service:worker"
for name,s in c["services"].items():
 assert not s.get("privileged")
 assert all(p["host_ip"] == "127.0.0.1" for p in s.get("ports",[]))
 assert not s.get("ports") or name == "web"
print("Live review: separate database/volume, loopback web, official OpenAI TLS tunnel, Docker-sandboxed worker and loopback synthetic warehouse.")'
live_compose build web model-egress
live_compose up -d --wait db model-egress migrate web
live_compose exec -T web python manage.py chat_live_review
live_compose up -d worker warehouse
BASE="$("$python_bin" - "$ENV_FILE" "$TRELLUM_PORT" <<'PY'
import sys
values = dict(line.rstrip().split('=', 1) for line in open(sys.argv[1]) if '=' in line and not line.startswith('#'))
print(values.get('TRELLUM_CHAT_LIVE_REVIEW_HTTPS_ORIGIN') or f'http://127.0.0.1:{sys.argv[2]}')
PY
)"
printf '\nLive-model review prepared with fabricated data. AI disabled; no key or provider call used.\n'
printf 'admin     %s/dev-login/?as=superuser\nmember    %s/dev-login/?as=developer:demo/demo\nviewer    %s/dev-login/?as=viewer:demo/demo\n' "$BASE" "$BASE" "$BASE"
printf 'Settings  %s/orgs/demo/settings/assistant\nChat      %s/s/demo/demo/chat\n' "$BASE" "$BASE"
printf 'Enter a key only in protected AI settings when ready. Test connection and Chat make billable calls.\n'
printf 'Use loopback/SSH access, or the configured HTTPS gateway with authentication on every request. Never expose the web port directly.\n'
