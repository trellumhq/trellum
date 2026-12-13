"""A partial or failed drill must supersede a previous pass."""
import json
import os
from pathlib import Path
import re
import subprocess

import pytest

pytestmark = pytest.mark.heavy


def _stub(path, body):
    path.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.parametrize("failure", ["", "create", "wrong-db", "restore", "empty", "audit", "drop", "missing"])
def test_restore_drill_reports_result_and_only_drops_its_own_scratch(tmp_path, failure):
    status = tmp_path / "drill.json"
    status.write_text('{"ok":true}', encoding="utf-8")
    if failure != "missing":
        (tmp_path / "db-20261212-0100.dump").touch()
    commands = tmp_path / "commands"
    commands.touch()
    _stub(tmp_path / "psql", r"""
echo "$*" >> "$COMMANDS"
for arg in "$@"; do cmd="$arg"; done
case "$cmd" in
  *"CREATE DATABASE"*) [ "$FAIL" != create ] ;;
  *"DROP DATABASE"*) [ "$FAIL" != drop ] ;;
  *"current_database()"*)
    if [ "$FAIL" = wrong-db ]; then echo live; else echo "${2##*/}" | cut -d '?' -f1; fi ;;
  *"count(*)"*) if [ "$FAIL" = empty ]; then echo 0; else echo 1; fi ;;
  *"core_auditlog"*) [ "$FAIL" != audit ] ;;
  *) exit 2 ;;
esac
""")
    _stub(tmp_path / "pg_restore", 'echo "$*" >> "$COMMANDS"\n[ "$FAIL" != restore ]')
    result = subprocess.run(
        ["/bin/sh", str(Path(__file__).resolve().parents[3] / "docker/restore_drill.sh")],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "FAIL": failure,
             "DATABASE_URL": "postgres://localhost/portal?sslmode=require",
             "BACKUP_DIR": str(tmp_path), "COMMANDS": str(commands)},
        timeout=10, capture_output=True, text=True,
    )
    assert (result.returncode == 0) == (not failure), result.stderr
    record = json.loads(status.read_text(encoding="utf-8"))
    assert record["ok"] == (not failure) and record["last_drill_at"]
    calls = commands.read_text(encoding="utf-8")
    if failure in ("create", "missing"):
        assert "DROP DATABASE" not in calls
    else:
        [created] = re.findall(r'CREATE DATABASE "([^"]+)"', calls)
        assert f'DROP DATABASE "{created}"' in calls
        assert f"/{created}?sslmode=require" in calls
    assert ("--exit-on-error" in calls) == (failure not in ("missing", "create", "wrong-db"))


@pytest.mark.parametrize(("failure", "remote"), [
    *((step, "test:/dedicated/") for step in ("", "dump", "verification", "archive", "mirror")),
    *(("invalid", target) for target in ("/local", "host:/", "host:relative", "host:/a/..", "host::/module")),
])
def test_failed_backup_is_reported_without_publishing_a_partial_dump(tmp_path, failure, remote):
    dest = tmp_path / "backups"
    dest.mkdir()
    previous = dest / "db-20200101-0000.dump"
    previous.write_bytes(b"previous")
    _stub(tmp_path / "pg_dump", r"""
for arg in "$@"; do case "$arg" in --file=*) echo new > "${arg#--file=}";; esac; done
[ "$FAIL" != dump ]
""")
    _stub(tmp_path / "pg_restore", '[ "$FAIL" != verification ]')
    _stub(tmp_path / "tar", 'touch "$2"\n[ "$FAIL" != archive ]')
    _stub(tmp_path / "rsync", 'touch "$BACKUP_DIR/called"\n[ "$FAIL" != mirror ]')
    _stub(tmp_path / "ssh", "exit 1")
    _stub(tmp_path / "sleep", "exit 42")
    result = subprocess.run(
        ["/bin/sh", str(Path(__file__).resolve().parents[3] / "docker/backup.sh")],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "FAIL": failure,
             "DATABASE_URL": "postgres://localhost/portal", "BACKUP_REMOTE_TARGET": remote,
             "BACKUP_DIR": str(dest)},
        timeout=10, capture_output=True, text=True,
    )
    assert result.returncode == 42, result.stderr
    status = json.loads((dest / "status.json").read_text())
    assert status["ok"] == status["off_host_copy"] == (not failure)
    if failure:
        assert status["backup_stamp"] is None
    else:
        assert (dest / f"db-{status['backup_stamp']}.dump").read_text().strip() == "new"
    assert previous.read_bytes() == b"previous"
    assert (dest / "called").exists() == (failure in ("", "mirror"))
    assert len(list(dest.glob("db-*.dump"))) == (2 if failure in ("", "mirror", "invalid") else 1)
    assert not list(dest.glob(".pending.*"))
