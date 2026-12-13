#!/usr/bin/env bash
set -euo pipefail
umask 077

reuse_reader=
if [[ ${1:-} == --reuse-reader-from ]]; then
    [[ $# -ge 2 ]] || { echo 'Pass a private QA reader JSON to --reuse-reader-from.' >&2; exit 2; }
    reuse_reader=$2
    shift 2
fi
if [[ ${1:-} == --help || ${1:-} == -h ]]; then
    echo 'Usage: start_lab.sh [--reuse-reader-from PRIVATE_CONNECTION_JSON] [YYYY-MM-DD]'
    exit 0
fi
[[ $# -le 1 ]] || { echo 'Expected at most one reference date.' >&2; exit 2; }
as_of=${1:-$(date -u +%F)}
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
state=$(mktemp -d /tmp/trellum-vertica-catalog.XXXXXX)
lab="trellum-vertica-catalog-${state##*.}"
lab=${lab,,}
image=opentext/vertica-k8s:25.4.0-0-minimal

printf 'Lab state: %s\n' "$state"
printf 'Cleanup: docker rm -f %s && docker volume rm %s\n' "$lab" "$lab"
curl --fail --silent --show-error --location --max-time 120 \
    'https://archive.ics.uci.edu/static/public/352/online+retail.zip' --output "$state/online-retail.zip"
uv run --no-project --with openpyxl==3.1.5 python "$here/retail_fixture.py" \
    "$state/online-retail.zip" "$state" "$as_of"
openssl rand -hex 24 > "$state/admin-password"
if [[ -n $reuse_reader ]]; then
    python3 - "$reuse_reader" "$state/reader-password" <<'PYTHON'
import json
import os
import re
import sys
from pathlib import Path

source, destination = map(Path, sys.argv[1:])
try:
    private = source.stat()
    if private.st_uid != os.getuid() or private.st_mode & 0o077:
        raise ValueError
    connection = json.loads(source.read_text())
    if not isinstance(connection, dict):
        raise ValueError
    password = connection.get("password", "")
    if (
        connection.get("host") != "127.0.0.1"
        or connection.get("database") != "trellumqa"
        or connection.get("user") != "qa_reader"
        or connection.get("tls_mode") != "disable"
        or not isinstance(password, str)
        or not re.fullmatch(r"[a-f0-9]{48}", password)
    ):
        raise ValueError
except (OSError, ValueError):
    raise SystemExit("Expected a private loopback QA reader connection file.") from None
destination.write_text(password + "\n")
PYTHON
else
    openssl rand -hex 24 > "$state/reader-password"
fi

docker volume create "$lab" > /dev/null
docker run --detach --name "$lab" --cpus=3 --memory=5g --pids-limit=1024 \
    --ulimit nofile=65536:65536 --publish 127.0.0.1::5433 \
    --mount "source=$lab,target=/lab" --user 0 --entrypoint sleep "$image" infinity > /dev/null
docker exec -i "$lab" bash -se <<'CONTAINER'
groupadd -g 995 dbadmin
useradd -u 997 -g 995 -M -d /home/dbadmin -s /bin/bash dbadmin
install -d -o 997 -g 995 -m 700 /lab/data /lab/tls
runuser -u dbadmin -- bash -ec '
    cd /lab/tls
    umask 077
    export VTMPDIR=/lab/tls
    gen_httpstls_json.sh >cert.log 2>&1
'
cd /opt/vertica/config/https_certs
install -o 997 -g 995 -m 600 /lab/tls/rootca_cert.pem rootca.pem
install -o 997 -g 995 -m 600 /lab/tls/dbadmin_cert.pem dbadmin.pem
install -o 997 -g 995 -m 600 /lab/tls/dbadmin_key.pem dbadmin.key
install -o 997 -g 995 -m 600 /lab/tls/httpstls.json httpstls.json
install -o 997 -g 995 -m 600 /lab/tls/nma_cert.pem vertica_https.pem
install -o 997 -g 995 -m 600 /lab/tls/nma_key.pem vertica_https.key
CONTAINER
docker exec -d --user 997:995 "$lab" node_management_agent
docker exec "$lab" bash -ec '
    for ((attempt=0; attempt<40; attempt++)); do
        if test -s /opt/vertica/config/node_management_agent.pid; then exit 0; fi
        sleep 0.25
    done
    cat /opt/vertica/log/node_management_agent.log >&2
    exit 1
'
lab_ip=$(docker inspect "$lab" --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')
docker exec -i --user 997:995 "$lab" vcluster create_db --db-name trellumqa \
    --hosts "$lab_ip" --catalog-path /lab/data --data-path /lab/data \
    --config-param HttpServerConf=/opt/vertica/config/https_certs/httpstls.json \
    --password-file - --startup-timeout 60 --force-cleanup-on-failure --skip-package-install \
    < "$state/admin-password"
docker cp "$state/admin-password" "$lab:/lab/admin-password"
docker cp "$state/retail.tsv" "$lab:/lab/retail.tsv"
docker exec "$lab" chown 997:995 /lab/admin-password /lab/retail.tsv

{
    printf "CREATE USER qa_reader IDENTIFIED BY '%s';\n" "$(cat "$state/reader-password")"
    cat "$here/seed.sql"
    python3 - <<'PY'
for index in range(1, 106):
    relation = f"aa_warehouse.inventory_history_{index:03d}"
    attributes = ", ".join(f"attribute_{number:02d} VARCHAR(32)" for number in range(1, 19))
    print(f"CREATE TABLE {relation} (snapshot_date DATE, inventory_units INTEGER, {attributes});")
    print(f"GRANT SELECT ON {relation} TO qa_reader;")
PY
} | docker exec -i --user 997:995 "$lab" bash -ec '
    export VSQL_PASSWORD=$(cat /lab/admin-password)
    exec vsql -X -q -v ON_ERROR_STOP=1 -U dbadmin -d trellumqa
'
port=$(docker port "$lab" 5433/tcp)
python3 - "$state" "${port##*:}" <<'PY'
import json
import sys
from pathlib import Path

state = Path(sys.argv[1])
config = {
    "host": "127.0.0.1",
    "port": int(sys.argv[2]),
    "database": "trellumqa",
    "user": "qa_reader",
    "password": (state / "reader-password").read_text().strip(),
    "tls_mode": "disable",
}
(state / "connection.json").write_text(json.dumps(config, indent=2) + "\n")
PY
uv run --no-project --with vertica-python==1.4.0 python "$here/verify_lab.py" "$state"
printf 'Reader connection: %s/connection.json\nOracle: %s/oracle.json\n' "$state" "$state"
