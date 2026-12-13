#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
    cat <<'HELP'
Usage: scripts/qa/vertica_chat/run.sh [--check | --runtime NAME | --handoff NAME | --dated NAME] LAB_STATE [ARTIFACT_DIR]

Qualify the dedicated local Vertica chat demo with Qwen3.5:9b.
LAB_STATE is the private directory printed by start_lab.sh.
Omit ARTIFACT_DIR to create a fresh private directory under /tmp.
--check validates the running demo, lab and model without warming the model
or submitting any messages. See the adjacent README for setup.
--handoff starts V02 on the named runtime and switches the same chat to the other runtime.
--dated runs the explicit date question as administrator and developer on trellum or opencode.
TRELLUM_VERTICA_CHAT_PROJECT selects the dedicated demo. LIVE_QA_WORKSPACE_RUNTIME
must match the runtime already selected through its organization AI settings.
HELP
}

die() { printf '%s\n' "$*" >&2; exit 1; }

check=0
selection=
extra=()
case ${1:-} in
    -h|--help) usage; exit 0 ;;
    --check) check=1; shift ;;
    --runtime|--handoff|--dated)
        selection=${2:-}
        [[ $selection == trellum || $selection == opencode ]] || die 'Select trellum or opencode.'
        export LIVE_QA_WORKSPACE_RUNTIME="$selection"
        if [[ $1 == --handoff ]]; then
            destination=opencode
            if [[ $selection == opencode ]]; then destination=trellum; fi
            extra=(--cases V02 --switch-to "$destination")
        elif [[ $1 == --dated ]]; then
            extra=(--cases V05,V06)
        fi
        shift 2 ;;
esac
[[ $# -ge 1 && $# -le 2 ]] || { usage >&2; exit 2; }
state=$(realpath -- "$1")
[[ -r "$state/connection.json" && -r "$state/oracle.json" ]] || die 'Expected a lab reader and oracle in LAB_STATE.'

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$here/../../.."
project=${TRELLUM_VERTICA_CHAT_PROJECT:-trellum-vertica-catalog-qa}
case "$project" in
    trellum-vertica-catalog-qa|trellum-vertica-opencode-qa) ;;
    *) die 'Select a dedicated Vertica Chat QA project.' ;;
esac
export TRELLUM_VERTICA_CHAT_PROJECT="$project"
web="$project-web-1"
worker="$project-worker-1"
model=qwen3.5:9b
runner=(uv run --no-project --with playwright==1.62.0 --with sqlglot==30.22.0 python)

for service in web worker; do
    container="$project-$service-1"
    identity=$(docker inspect --type container --format \
        '{{.State.Running}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.Image}}' \
        "$container") || die "Start the dedicated $project demo first."
    read -r running actual_project actual_service image <<< "$identity"
    [[ $running == true && $actual_project == "$project" && $actual_service == "$service" ]] \
        || die "Expected a running $service service in the dedicated $project demo."
    if [[ $service == web ]]; then
        web_image=$image
    else
        [[ $image == "$web_image" ]] || die "Demo web and worker images differ ($web_image and $image). Rebuild the demo together."
    fi
done
printf 'Verified web and worker image: %s\n' "$web_image"

web_binding=$(docker port "$web" 8050/tcp)
[[ $web_binding =~ ^127\.0\.0\.1:[0-9]+$ ]] || die 'Expected exactly one loopback web binding.'
python3 - "$state/oracle.json" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

oracle = json.loads(Path(sys.argv[1]).read_text())
day = datetime.now(timezone.utc).date().isoformat()
if oracle.get("as_of") != day or day not in oracle.get("daily", {}):
    raise SystemExit("Expected the real workbook oracle anchored to today's UTC date. Start a fresh lab.")
PY

# Use the same Docker DNS aliases as the desktop profile. The check uses Ollama's
# installed-model listing and never sends an inference request.
model_digest=$(docker exec -i "$web" python - "$model" "$check" <<'PY'
import json
import socket
import sys
from urllib.request import ProxyHandler, Request, build_opener

model, check = sys.argv[1:]
with socket.create_connection(("catalog-warehouse", 5433), timeout=5):
    pass
client = build_opener(ProxyHandler({}))
base = "http://catalog-model.local:11434"
with client.open(f"{base}/api/tags", timeout=5) as response:
    installed = {entry["name"]: entry["digest"] for entry in json.load(response)["models"]}
    if model not in installed:
        raise SystemExit(f"Load {model} in the Ollama fixture before running QA.")
if check == "0":
    request = Request(f"{base}/api/generate", json.dumps({
        "model": model, "prompt": "", "stream": False, "keep_alive": "30m",
    }).encode(), {"Content-Type": "application/json"})
    with client.open(request, timeout=120) as response:
        if not json.load(response).get("done"):
            raise SystemExit("Ollama did not complete the model warmup.")
print(installed[model])
PY
)
export LIVE_QA_IMAGE_ID="$web_image" LIVE_QA_MODEL_DIGEST="$model_digest"

if (( check )); then
    "${runner[@]}" scripts/live_workspace_qa/run.py --profile vertica --collect
    printf 'Ready at http://%s with %s and a warehouse for today.\n' "$web_binding" "$model"
    exit 0
fi

uv run --no-project --with vertica-python==1.4.0 python "$here/verify_lab.py" "$state" --today
uv run --no-project --with vertica-python==1.4.0 --with sqlglot==30.22.0 python "$here/check_catalog.py" "$state"
python3 "$here/portal_setup.py" --model "$model" < "$state/connection.json"
if [[ -n $selection ]]; then
    "${runner[@]}" "$here/select_runtime.py" "$selection"
fi
artifacts=${2:-$(mktemp -d /tmp/trellum-vertica-chat.XXXXXX)}
printf 'Private QA artifacts: %s\n' "$artifacts"

# Do not inherit credentials, transport overrides or actor state for another QA instance.
unset LIVE_QA_PROXY_USER LIVE_QA_PROXY_PASSWORD LIVE_QA_PROXY_PASSWORD_FILE LIVE_QA_PROXY_LOG \
    LIVE_QA_LOOPBACK LIVE_QA_TLS_SPKI LIVE_QA_SUPERUSER_STATE LIVE_QA_DEVELOPER_STATE LIVE_QA_VIEWER_STATE
export LIVE_QA_DJANGO='["python","manage.py"]'
exec "${runner[@]}" scripts/live_workspace_qa/run.py --profile vertica \
    --vertica-oracle "$state/oracle.json" --live --dev-login \
    --origin "http://$web_binding" --audit-container "$web" --org demo --studio demo \
    --sales-source retail_warehouse --model "$model" --artifacts "$artifacts" \
    --max-cost-usd 1 --max-tokens 500000 --max-messages 7 --turn-seconds 480 "${extra[@]}"
