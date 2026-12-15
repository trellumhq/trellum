"""Deployment health checks — shared by `manage.py doctor` and /system."""
from __future__ import annotations

import shutil
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from django.conf import settings
from django.db import connections

#: Below this, the data volume is reported as failing rather than merely tight.
FREE_SPACE_WARN_GB = 2.0
#: An upload is refused if it would leave less than this free, whatever the
#: org's storage quota says — the volume is shared by every tenant and by the
#: builds themselves.
FREE_SPACE_RESERVE_BYTES = 1024 ** 3
_QUICK_SCHEMA_TTL_SECONDS = 30
_quick_schema_cache: tuple[float, tuple[str, list[str]]] | None = None


def worker_facts():
    """Current DB aggregate, with a bounded mismatch preview, never all rows."""
    from django.db.models import Count, Q, Sum
    from apps.runner.models import WorkerHeartbeat

    alive = WorkerHeartbeat.alive()
    runners = Q(role__in=(WorkerHeartbeat.ROLE_ALL, WorkerHeartbeat.ROLE_RUNNER))
    coordinators = Q(role__in=(WorkerHeartbeat.ROLE_ALL, WorkerHeartbeat.ROLE_COORDINATOR))
    mismatch = runners & ~Q(sandbox_mode="docker")
    result = alive.aggregate(
        total=Count("pk"), runners=Count("pk", filter=runners),
        coordinators=Count("pk", filter=coordinators),
        running=Sum("running_count", filter=runners, default=0),
        capacity=Sum("max_concurrent", filter=runners, default=0),
        sandbox_mismatches=Count("pk", filter=mismatch),
        private_analysis_ready=Count("pk", filter=runners & Q(private_analysis_mode="docker")),
        private_analysis_off=Count("pk", filter=runners & Q(private_analysis_mode="off")),
        private_analysis_errors=Count("pk", filter=runners & Q(private_analysis_mode="error")),
    )
    result["mismatched_ids"] = list(alive.filter(mismatch).order_by("worker_id", "pk")
                                    .values_list("worker_id", flat=True)[:5]) if result["sandbox_mismatches"] else []
    return result


def free_bytes() -> int:
    """Free bytes on the data volume, or a large number if unknowable."""
    try:
        return shutil.disk_usage(settings.DATA_DIR).free
    except OSError:
        return 1 << 62


def _inspect_sandbox_network() -> dict | None:
    """The sandbox network's attributes, or None when Docker is unreachable."""
    try:
        import docker

        return docker.from_env().networks.get(settings.TRELLUM_SANDBOX_NETWORK).attrs
    except Exception:  # noqa: BLE001 — no socket is the normal case in `web`
        return None


def _sandbox_egress_state() -> str:
    """Whether tenant report code can reach the internet, checked not assumed.

    The old answer was a host firewall script (docker/harden-sandbox-net.sh)
    whose own comment called the metadata-endpoint rule MANDATORY on a cloud VM
    — and which nothing ran, enforced or verified, so `doctor` reported green on
    a box whose sandboxes could read IMDS.

    Reading the network's `internal` flag from the daemon answers it directly:
    it is the property that actually decides, rather than evidence that somebody
    once ran a script.
    """
    if settings.TRELLUM_SANDBOX_EGRESS == "open":
        return "OPEN (TRELLUM_SANDBOX_EGRESS=open — tenant code can reach the internet)"

    attrs = _inspect_sandbox_network()
    if attrs is None:
        # The web container has no Docker socket, which is the normal case.
        return "denied (configured; not verifiable from here)"
    if attrs.get("Internal"):
        return "denied (internal network)"
    # Configured to deny but the network says otherwise: it was created by an
    # older release, and Docker will not change `internal` in place. Reporting
    # "denied" here would be a lie the operator acts on.
    return (
        f"MISCONFIGURED — the {settings.TRELLUM_SANDBOX_NETWORK} network is not internal; "
        f"recreate it with `docker network rm {settings.TRELLUM_SANDBOX_NETWORK}` while "
        f"no builds are running"
    )


def _reclaimable_detail() -> str:
    """Bytes past their retention window, as a size — never as an exception.

    A walk of the data volume must not be able to fail the check it decorates:
    an unreadable directory says nothing about whether cleanup is still
    running, which is what this check is actually for.
    """
    from apps.core import retention

    try:
        freed = retention.reclaimable_bytes()
    except Exception as exc:  # noqa: BLE001 — an aside, not the check
        return f"(unmeasurable: {type(exc).__name__})"
    for unit in ("B", "KB", "MB", "GB"):
        if freed < 1024 or unit == "GB":
            return f"{freed:.0f} {unit}" if unit == "B" else f"{freed:.1f} {unit}"
        freed /= 1024
    return f"{freed:.1f} GB"


def _cached_schema_state() -> tuple[str, list[str]]:
    """Migration state cached for one shell polling interval."""
    global _quick_schema_cache

    now = time.monotonic()
    if _quick_schema_cache and now - _quick_schema_cache[0] < _QUICK_SCHEMA_TTL_SECONDS:
        return _quick_schema_cache[1]

    from apps.core.version import schema_state

    state = schema_state()
    _quick_schema_cache = (now, state)
    return state


def run_checks(*, quick: bool = False) -> list[dict]:
    """[{label, ok, detail}] — never raises.

    ``quick`` is the local-only subset used by the persistent operator shell.
    It deliberately avoids network, Docker, subprocess, crypto, and directory
    walk probes so normal page loads stay bounded.
    """
    results: list[dict] = []

    def check(label: str, fn):
        try:
            results.append({"label": label, "ok": True, "detail": fn() or "ok"})
        except Exception as exc:  # noqa: BLE001
            results.append({"label": label, "ok": False, "detail": str(exc)})

    def db():
        with connections["default"].cursor() as cur:
            cur.execute("SELECT version()")
            return cur.fetchone()[0].split(",")[0]

    if not quick:
        check("database", db)

    def crypto():
        from apps.core.crypto import decrypt_str, encrypt_str

        assert decrypt_str(encrypt_str("doctor")) == "doctor"
        return "encrypt/decrypt round-trip"

    if not quick:
        check("SECRET_ENCRYPTION_KEY", crypto)

    def volume():
        root = settings.DATA_DIR
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / ".doctor-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except PermissionError as exc:
            # The classic upgrade failure: the image now runs unprivileged, but
            # a volume created by an older root-running image is still owned by
            # root. Say so, and say what fixes it.
            import os

            if not hasattr(os, "getuid"):  # Windows dev box
                raise RuntimeError(f"{exc}. {root} is not writable.") from exc
            uid, gid = os.getuid(), os.getgid()
            raise RuntimeError(
                f"{exc}. The portal runs as uid {uid} but {root} is not "
                f"writable by it — usually a data volume created by an older, "
                f"root-running image. Fix once with the stack stopped: "
                f"docker compose run --rm --user root web "
                f"chown -R {uid}:{gid} /data"
            ) from exc
        return str(root)

    if not quick:
        check("data volume writable", volume)

    def report_storage():
        """Prove the configured store is reachable before a build depends on it.

        A publish failure is only discovered at the end of a build otherwise —
        the most expensive possible moment to learn that a bucket name is wrong.
        """
        from apps.core import storage

        return storage.probe()

    if not quick:
        check("report storage", report_storage)

    def report_access():
        """Prove report content is not readable without authentication.

        The most important check on an edge-served install: it fires an
        anonymous, credential-less request at the public content origin and
        demands it be refused. A 200 here means report data is world-readable —
        so this fails hard, which is the whole point of surfacing it in doctor
        rather than discovering it from a viewer (or an attacker).

        On the proxy posture there is nothing exposed and this is a note. On
        edge-signed it also parses the signing key, so a bad PEM surfaces here
        rather than on the first report page.
        """
        from apps.core import cdn

        detail = cdn.probe_exposure()  # raises on exposure or unverifiable
        if cdn.signs_grants():
            cdn._private_key()  # a bad key would 500 the first real grant
            detail += "; grant signing key ok"
        return detail

    if not quick:
        check("report access", report_access)

    def free_space():
        usage = shutil.disk_usage(settings.DATA_DIR)
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        detail = f"{free_gb:.1f} GB free of {total_gb:.1f} GB"
        # Uploaded data-source files are the one thing on this volume that is
        # not rebuildable, and a full volume takes the whole instance down —
        # not just whoever filled it.
        if free_gb < FREE_SPACE_WARN_GB:
            raise RuntimeError(f"{detail} — uploads and builds will start failing")
        return detail

    check("data volume free space", free_space)

    def git():
        if shutil.which("git") is None:
            raise RuntimeError("git is not installed (required for reports-repo sync)")
        return subprocess.check_output(["git", "--version"], text=True).strip()

    if not quick:
        check("git", git)

    def framework():
        import trellum  # noqa: F401
        from apps.core.version import framework_tag
        from trellum.meta import META_SCHEMA_VERSION

        return (
            f"importable, meta schema v{META_SCHEMA_VERSION}, "
            f"release {framework_tag()}"
        )

    if not quick:
        check("framework", framework)

    def migrations():
        """Is the schema in step with the code?

        `migrate` runs in its own one-shot container, and nothing downstream
        noticed when it failed: a web container serving against a stale schema
        reported perfectly healthy, right up until a query hit a column that
        was not there. This is the check that makes a half-finished upgrade
        visible instead of latent.
        """
        from apps.core.version import SCHEMA_OK, SCHEMA_PENDING, schema_state

        state, pending = _cached_schema_state() if quick else schema_state()
        if state == SCHEMA_OK:
            return "schema matches the code"
        if state == SCHEMA_PENDING:
            shown = ", ".join(pending[:5])
            if len(pending) > 5:
                shown += f", +{len(pending) - 5} more"
            raise RuntimeError(
                f"{len(pending)} migration(s) not applied ({shown}). The schema is "
                f"behind this image — run `docker compose run --rm migrate`."
            )
        raise RuntimeError("could not read migration state from the database")

    check("migrations", migrations)

    def backups():
        """Is there a recent, verified backup?

        This is the highest-value alert in the product. The bundled database
        has no replication and no point-in-time recovery, so for the default
        topology these dumps are the whole recovery story — and the classic way
        to discover a backup system has been dead for six weeks is to need it.
        """
        from apps.core import backups as backup_state

        st = backup_state.state()
        if not st.configured:
            raise RuntimeError(
                f"no backup directory at {backup_state.backup_dir()}. The backup "
                f"service is part of the default stack — check `docker compose ps backup`."
            )
        if st.last_success_at is None:
            raise RuntimeError(st.detail or "no backup has ever succeeded")

        age = st.age_hours
        limit = settings.BACKUP_MAX_AGE_HOURS
        where = "off-host copy" if st.off_host_copy else "THIS HOST ONLY"
        if age > limit:
            raise RuntimeError(
                f"newest verified backup is {age:.0f}h old (limit {limit}h): "
                f"{st.detail or 'backups have stopped'}"
            )
        if not st.ok:
            raise RuntimeError(
                f"last backup run failed ({st.detail}); newest good one is {age:.0f}h old"
            )
        drilled_at, drill_ok = backup_state.last_drill()
        if drilled_at is None:
            drill = "never restore-tested"
        elif drill_ok:
            days = (datetime.now(timezone.utc) - drilled_at).days
            drill = f"restore-tested {days}d ago"
        else:
            raise RuntimeError(
                f"the last restore drill FAILED — check the drill output "
                f"(newest verified dump is {age:.0f}h old)"
            )

        if not st.off_host_copy:
            # Not a failure — plenty of installs accept it — but it must not be
            # invisible, because it is the difference between a backup and
            # disaster recovery.
            return (f"verified {age:.0f}h ago, {drill}, kept on this host only "
                    f"(set BACKUP_REMOTE_TARGET)")
        return f"verified {age:.0f}h ago, {drill}, {where}"

    check("backups", backups)

    def retention():
        """Is anything still deleting the tables that only grow?

        Run rows, audit rows, sessions and assistant transcripts have no natural
        ceiling. The failure mode is not dramatic — the disk fills months later
        on an instance nobody was watching — which is exactly why it needs to be
        a check rather than a thing you notice.

        Since the data windows landed it answers a second question too: how
        much is sitting there past its window right now. That number is the
        one an operator acts on, and on a healthy instance it is near zero
        because cleanup ran last night.
        """
        from apps.core.models import OpsState

        if not settings.CLEANUP_ENABLED:
            return "disabled (CLEANUP_ENABLED=false)"

        row = OpsState.objects.filter(key="cleanup").first()
        if row is None:
            raise RuntimeError(
                "cleanup has never run. It is scheduled on the coordinator — "
                "check that one is alive, or run `manage.py cleanup` by hand."
            )

        age_h = (datetime.now(timezone.utc) - row.ran_at).total_seconds() / 3600
        limit = settings.CLEANUP_MAX_AGE_HOURS
        removed = sum((row.payload or {}).get("removed", {}).values())
        if age_h > limit:
            raise RuntimeError(
                f"cleanup last ran {age_h:.0f}h ago (limit {limit}h) — retention "
                f"has stopped and these tables only grow"
            )
        if not row.ok:
            failed = ", ".join((row.payload or {}).get("failures", {})) or "unknown"
            raise RuntimeError(f"last cleanup had failing target(s): {failed}")
        from apps.assistant.retention import effective_retention_days
        assistant_days = effective_retention_days()
        from apps.orgs.models import Organization
        assistant_enabled = bool(assistant_days) or Organization.objects.exclude(inactive_chat_days=None).exclude(inactive_chat_days=0).exists()
        coordinator = OpsState.objects.filter(key='assistant_retention_coordinator').first()
        if coordinator and not coordinator.ok:
            raise RuntimeError('assistant policy coordinator failed; inspect assistant_retention_coordinator OpsState')
        assistant = OpsState.objects.filter(key='cleanup_assistant').first()
        if assistant_enabled and assistant is None:
            raise RuntimeError('assistant cleanup has never run; other targets do not establish its progress')
        if assistant and assistant_enabled:
            facts = assistant.payload or {}
            if not assistant.ok:
                raise RuntimeError('assistant cleanup has failures or deferred work; inspect cleanup_assistant OpsState')
            if (datetime.now(timezone.utc) - assistant.ran_at).total_seconds() > limit * 3600:
                raise RuntimeError('assistant cleanup progress is stale')
            completed = facts.get('last_completed_at')
            started = facts.get('sweep_started_at')
            stamp = completed or started
            if stamp and (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds() > limit * 3600:
                raise RuntimeError('assistant cleanup has not completed a pass within the retention health window')
        detail = f"ran {age_h:.0f}h ago, removed {removed} item(s)"
        return detail if quick else f"{detail}, {_reclaimable_detail()} reclaimable"

    check("retention", retention)

    def worker():
        facts = worker_facts()
        if not facts["total"]:
            raise RuntimeError("no live worker heartbeat (is the worker container running?)")
        # Each half fails differently and silently: no runner means builds
        # queue forever; no coordinator means schedules never fire.
        if not facts["runners"]:
            raise RuntimeError(
                "no live runner — builds will queue forever "
                f"({facts['coordinators']} coordinator(s) alive)"
            )
        if not facts["coordinators"]:
            raise RuntimeError(
                "no live coordinator — repository sync is paused and scheduled reports "
                "will not fire "
                f"({facts['runners']} runner(s) alive)"
            )
        return (
            f"{facts['runners']} runner(s), {facts['coordinators']} coordinator(s), "
            f"{facts['running']}/{facts['capacity']} builds running"
        )

    check("worker", worker)

    def sandbox():
        """Are report builds sandboxed? This check usually runs in the web
        container, which has no Docker socket, so it judges by the configured
        mode and what live runners actually report — not by probing here."""
        from apps.runner.sandbox import sandbox_mode

        mode = sandbox_mode()
        if mode != "docker":
            if settings.DEBUG:
                return f"{mode!r} (DEBUG — dev instance)"
            raise RuntimeError(
                f"TRELLUM_SANDBOX={mode!r}: tenant report code runs unsandboxed. "
                f"Set TRELLUM_SANDBOX=docker in production."
            )

        facts = worker_facts()
        if not facts["runners"]:
            # Absence of a runner is the worker check's job, not this one.
            return "configured 'docker' (no live runner to confirm)"
        if facts["sandbox_mismatches"]:
            shown = ", ".join(facts["mismatched_ids"])
            remaining = facts["sandbox_mismatches"] - len(facts["mismatched_ids"])
            if remaining:
                shown += f", +{remaining} more"
            raise RuntimeError(
                f"TRELLUM_SANDBOX=docker but runner(s) {shown} report "
                f"a different mode — they may have failed sandbox preflight."
            )
        egress = _sandbox_egress_state()
        return f"docker on {facts['runners']} runner(s), egress {egress}"

    if not quick:
        check("report sandbox", sandbox)

    def private_report_runtime():
        """Status of private AI workspace report/analysis execution."""
        from apps.assistant import private_runtime

        enabled = bool(getattr(settings, "TRELLUM_ANALYSIS_ENABLED", False))
        facts = worker_facts()
        if not enabled:
            if facts["private_analysis_ready"]:
                raise RuntimeError(
                    "TRELLUM_ANALYSIS_ENABLED=false on web, but live runner(s) have private "
                    "execution enabled — set TRELLUM_ANALYSIS_ENABLED=true on web too."
                )
            return "disabled (TRELLUM_ANALYSIS_ENABLED=false — interactive private report builds off)"

        backend = str(getattr(settings, "TRELLUM_ANALYSIS_BACKEND", "") or "").strip().lower()
        if backend != "docker":
            raise RuntimeError(
                f"TRELLUM_ANALYSIS_ENABLED=true requires TRELLUM_ANALYSIS_BACKEND=docker (got {backend!r})."
            )
        image = (
            getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_IMAGE", "")
            or getattr(settings, "TRELLUM_SANDBOX_IMAGE", "")
        )
        if not image:
            raise RuntimeError(
                "TRELLUM_ANALYSIS_ENABLED=true requires TRELLUM_PRIVATE_ANALYSIS_IMAGE to be set."
            )
        if not facts["runners"]:
            suffix = "; disabled in Instance settings" if not private_runtime.instance_enabled() else ""
            return f"configured 'docker' ({image}; no live runner to confirm{suffix})"
        if facts["private_analysis_errors"]:
            raise RuntimeError(
                f"{facts['private_analysis_errors']} runner(s) failed private report runtime preflight — "
                f"verify TRELLUM_PRIVATE_ANALYSIS_IMAGE ({image}) and Docker socket access."
            )
        if not facts["private_analysis_ready"] and facts["private_analysis_off"]:
            raise RuntimeError(
                "TRELLUM_ANALYSIS_ENABLED=true on web, but no live runner has it enabled — "
                "set TRELLUM_ANALYSIS_ENABLED=true on worker/runner."
            )
        if not private_runtime.instance_enabled():
            return (
                f"disabled in Instance settings "
                f"(docker ready on {facts['private_analysis_ready']}/{facts['runners']} runner(s))"
            )
        if not facts["private_analysis_ready"]:
            return f"configured 'docker' ({image}; awaiting runner heartbeat)"
        return f"docker on {facts['private_analysis_ready']}/{facts['runners']} runner(s) ({image})"

    if not quick:
        check("private report runtime", private_report_runtime)

    def production_readiness():
        """Configuration that is fine to evaluate with and wrong to run on.

        These are not code faults, so nothing else surfaces them — and each one
        is discovered at the worst possible moment otherwise: the bundled
        database when a disk fills, DEBUG when a traceback reaches a user.
        """
        if settings.DEBUG:
            return "skipped (DEBUG is on — development instance)"

        problems = []
        notes = []
        db_host = settings.DATABASES.get("default", {}).get("HOST", "")
        if db_host in ("db", "localhost", "127.0.0.1", ""):
            # One VM running web, worker and db together is the supported
            # default topology, so the bundled database is not itself a fault —
            # failing on it condemned the install the product recommends.
            #
            # What actually threatens the data is running it with nothing to
            # restore from. That is the condition, and now that the `backups`
            # check exists it can be stated precisely instead of as advice.
            from apps.core import backups as backup_state

            st = backup_state.state()
            if st.last_success_at is None:
                problems.append(
                    f"bundled database (host {db_host or 'local'!r}) with no verified "
                    f"backup: it has no replication and no point-in-time recovery, so "
                    f"there is currently nothing to restore from"
                )
            else:
                notes.append(
                    f"bundled database (host {db_host or 'local'!r}) — supported; it has "
                    f"no replication or point-in-time recovery, so the nightly backup is "
                    f"the whole recovery story"
                    + ("" if st.off_host_copy else " (and it is not copied off this host)")
                )
        if "*" in getattr(settings, "ALLOWED_HOSTS", []):
            problems.append("ALLOWED_HOSTS contains '*', which disables host validation")
        base_url = getattr(settings, "PORTAL_BASE_URL", "")
        parsed = urlsplit(base_url)
        if parsed.scheme == "http" and parsed.hostname != "localhost":
            problems.append("PORTAL_BASE_URL is plain HTTP")
        elif parsed.scheme not in ("http", "https") or not parsed.hostname:
            problems.append("PORTAL_BASE_URL needs a valid HTTP or HTTPS origin")

        if problems:
            raise RuntimeError("; ".join(problems))
        if notes:
            return "; ".join(notes)
        return "no evaluation-only settings in use"

    if not quick:
        check("production readiness", production_readiness)
    return results


def health_summary(checks: list[dict]) -> dict:
    """Small, non-sensitive operator-shell summary of quick health checks."""
    failures = [check for check in checks if not check.get("ok")]
    if not failures:
        return {
            "status": "ok",
            "message": "",
            "detail": "",
            "failure_count": 0,
        }

    worker = next((check for check in failures if check.get("label") == "worker"), None)
    status = "error"
    if worker:
        worker_detail = str(worker.get("detail", "")).lower()
        if worker_detail.startswith("no live coordinator"):
            message = "Coordinator offline"
            detail = "Repository sync and scheduled reports are paused"
        elif worker_detail.startswith("no live runner"):
            message = "Worker offline"
            detail = "Report builds are paused"
        elif worker_detail.startswith("no live worker heartbeat"):
            message = "Worker offline"
            detail = "Repository sync, report builds, and scheduled reports are paused"
        else:
            status = "unknown"
            message = "System health unavailable"
            detail = "Open System health for details"
    else:
        message = f"System needs attention ({len(failures)})"
        detail = "Open System health for details"

    return {
        "status": status,
        "message": message,
        "detail": detail,
        "failure_count": len(failures),
    }


def quick_health_summary() -> dict:
    """Quick shell status that degrades safely if the checker itself fails."""
    try:
        return health_summary(run_checks(quick=True))
    except Exception:  # noqa: BLE001 — status UI must never break its host page
        return {
            "status": "unknown",
            "message": "System health unavailable",
            "detail": "Open System health for details",
            "failure_count": 0,
        }
