"""Report subprocess execution — the sacred pipeline, ported from
``portal/jobs.py``.

Invariants preserved verbatim from the legacy JobManager (and covered by
tests, because they are the whole product):

- Builds run ``[sys.executable, -m, trellum.run, <sandbox report dir>,
  --no-serve, ...]`` with ``cwd`` = this repository's root, so THIS
  repository's ``trellum/`` wins ``sys.path`` over any ``trellum/`` inside
  the served project (for ``python -m``, cwd is ``sys.path[0]`` and beats
  PYTHONPATH).
- ``FW_PROJECT_ROOT`` is passed absolute, always.
- The report dir is copied into a per-run sandbox (git sync cannot touch an
  in-flight build), including ``reports/_*`` shared-helper siblings.
- Timeout ladder: SIGTERM at ``TRELLUM_RUN_TIMEOUT`` seconds, SIGKILL 5 s later.
- On failure, ``trellum.meta.write_error`` puts the error where the
  registry (and the UI) will find it.

New here: state lives on the ``Run`` row instead of in-memory dicts, live
logs live under ``<DATA_DIR>/tmp/runs/<run id>/`` so the web containers can
tail them, and the child environment is built from an ALLOWLIST — report
code is arbitrary tenant code and must never see portal secrets.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_tz
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.utils import timezone as dj_tz

from apps.runner.models import Run
from apps.runner.safe_copy import safe_copyfile, safe_copytree
from apps.runner.sandbox import DockerSandbox, sandbox_mode

logger = logging.getLogger("trellum.runner")
_KILL_SIGNAL = getattr(signal, "SIGKILL", 9)

#: Project-root files the framework reads while a report builds, and that the
#: portal must both sync into the studio project and stage into each run's
#: sandbox copy. config.yaml carries the repo's declared `theme:` (synced by
#: apps.reports.scan.sync_studio_registry into Studio.repo_theme, and staged
#: here so trellum.project.load_project_config() sees it during the build --
#: see trellum.themes.resolve_theme's project-config fallback); its
#: `extensions:` block, if a repo happens to also declare one, is always
#: shadowed by FW_EXTENSIONS_JSON below (trellum.project.load_extensions
#: checks the env var first), so the portal's own extensions injection can
#: never be clobbered by a synced file. Data sources are still materialized
#: separately, not copied.
PROJECT_ROOT_BUILD_FILES = ("metrics.yaml", "events.yaml", "config.yaml")


def project_root_materialized_files() -> tuple[str, ...]:
    """Every project-root file the portal puts into a studio's project.

    The build files above, plus the assistant's briefing. Both ways a
    project arrives -- ``apps.runner.gitsync`` for a git-backed studio and
    ``import_project`` for a seeded one -- must materialize the same set,
    or a file works on one path and silently does not exist on the other.
    That has already happened once: the assistant's original context
    paths were read from a project root nothing ever wrote them to.

    Note the asymmetry this deliberately preserves: everything here is
    *materialized*, but only ``PROJECT_ROOT_BUILD_FILES`` is *staged into
    the build sandbox*. No build reads the assistant's file.
    """
    from apps.assistant.system_prompt import PROJECT_CONTEXT_FILE

    return (*PROJECT_ROOT_BUILD_FILES, PROJECT_CONTEXT_FILE)


_CHEVRON_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6">'
    '</polyline></svg>'
)

# The lattice mark in monochrome (currentColor) so it sits on any report
# theme's header color — the report header is the bridge surface.
_LATTICE_SVG = (
    '<svg viewBox="0 0 40 40" width="15" height="15" aria-hidden="true" '
    'style="vertical-align:-2px;margin-right:2px">'
    '<g stroke="currentColor" stroke-width="2.6" opacity="0.45">'
    '<line x1="8" y1="8" x2="8" y2="32"/><line x1="20" y1="8" x2="20" y2="32"/>'
    '<line x1="32" y1="8" x2="32" y2="32"/></g>'
    '<circle cx="8" cy="32" r="4.4" fill="currentColor"/>'
    '<circle cx="20" cy="20" r="4.4" fill="currentColor" opacity="0.75"/>'
    '<circle cx="32" cy="8" r="4.4" fill="currentColor"/></svg>'
)

#: Environment variables a report subprocess may inherit from the worker.
#: Everything else is dropped: DATABASE_URL, SESSION_SECRET_KEY,
#: SECRET_ENCRYPTION_KEY and friends must never reach tenant code.
ENV_ALLOWLIST = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "PROGRAMDATA", "NUMBER_OF_PROCESSORS",
    "LANG", "LANGUAGE", "TZ", "PYTHONIOENCODING", "PYTHONUTF8",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
}
ENV_ALLOW_PREFIXES = ("LC_",)


def breadcrumb_nav_html(org, studio) -> str:
    """The trellum breadcrumb injected into report headers: lattice glyph,
    org (→ hub), studio (→ dashboard). The studio link keeps the
    ``fw-back-link`` class — it is the host-contract canary the e2e suite
    asserts on, and the framework already styles it as a translucent pill
    that sits on any header color."""
    import html as _html

    org_name = _html.escape(org.name)
    studio_name = _html.escape(studio.name)
    return (
        f"{_LATTICE_SVG}"
        # /?org=<slug>, never a bare "/": the hub opens whatever org the
        # session last remembered, which is not necessarily THIS report's
        # org — the shell's own org crumb carries the same query for the
        # same reason.
        f'<a class="fw-crumb" href="/?org={org.slug}" '
        f'style="color:inherit;opacity:.85;text-decoration:none">{org_name}</a>'
        f'<span class="fw-crumb-sep" style="opacity:.5">▸</span>'
        f'<a class="fw-back-link" href="/s/{org.slug}/{studio.slug}/" '
        f'title="Back to {studio_name}">{_CHEVRON_SVG}{studio_name}</a>'
    )


def portal_extensions(studio) -> dict:
    """What the portal injects into every report it builds, via the
    framework's neutral ``extensions`` contract. Per-studio: the breadcrumb's
    back link points at the studio's dashboard."""
    return {
        "nav_html": breadcrumb_nav_html(studio.org, studio),
        # Live queries (M1): where a built report page POSTs to re-run a
        # query it declared in _live_queries.json. Per-studio like the rest
        # of this dict, so the report slug travels as a literal "{slug}"
        # placeholder the framework substitutes at build time (both
        # str.format- and str.replace-friendly). The portal only advertises
        # the URL; the framework decides how the page uses it.
        "live_query_url": (
            f"/s/{studio.org.slug}/{studio.slug}/api/reports/{{slug}}/live-query"
        ),
        "scripts": [
            # The report-page "Options" menu host (static/report_menu.js)
            # MUST load before the three widget scripts below: they each
            # call window.__reportMenu.register(...) instead of mounting
            # their own header button, so the registry has to already
            # exist. All four are `defer` scripts (trellum/rendering/
            # html_builder.py), which execute in document order -- this
            # ordering is what makes that safe.
            "/api/reports/menu-widget.js",
            "/api/assistant/widget.js",
            # Theming redesign: wires the report's own theme picker to POST
            # its choice to the per-studio setter instead of writing
            # localStorage only -- see static/report_theme_widget.js. Does
            # not call window.__reportMenu.register(), so it has no
            # ordering dependency on menu-widget.js above.
            "/api/reports/theme-widget.js",
            "/api/reports/delivery-widget.js",
            # Public share links (internal planning#6): baked into every build like
            # the two widgets above, but its Options menu item only
            # registers for viewers who can manage links -- see
            # static/report_share.js.
            "/api/reports/share-widget.js",
            # View analytics (internal planning#4): "Activity" panel, same
            # register-only-if-permitted gating -- see
            # static/report_views.js.
            "/api/reports/views-widget.js",
            # "Metrics in this report" panel (semantic-layer Phase 2): reads
            # the build's own claimed metrics against the studio's synced
            # definitions -- see static/report_metrics.js.
            "/api/reports/metrics-widget.js",
        ],
    }


def child_env(studio, extra: dict | None = None) -> dict:
    """Allowlisted environment for a report subprocess."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ENV_ALLOWLIST or k.startswith(ENV_ALLOW_PREFIXES)
    }
    env["FW_EXTENSIONS_JSON"] = json.dumps(portal_extensions(studio))
    # Absolute, always: the child's cwd is the portal repo root, so a
    # relative project root would resolve against the wrong directory.
    env["FW_PROJECT_ROOT"] = str(Path(studio.project_root).resolve())
    # Builds always write to the local project root, whatever the portal's own
    # storage backend is. The framework's S3 layout is single-project (top-level
    # prefix == report slug), which cannot express org/studio, so the portal
    # publishes the finished directory itself under a tenant-scoped prefix —
    # see apps.core.storage. Set explicitly rather than left to the allowlist:
    # inheriting a bucket backend here would have each build upload itself to
    # the wrong place.
    #
    # BI_, not TRELLUM_: this is the framework's own environment contract, read
    # by its runner, and it did not move when the portal's settings were
    # renamed. Without it a --production build stops with "requires an output
    # backend" and names a variable nobody has set.
    env["BI_STORAGE_BACKEND"] = "local"
    # A portal build never asks the releases feed (trellum/update_check.py):
    # the portal's own check is opt-in and answers on /system, and a sandbox
    # has no egress to try with anyway.
    env["FW_UPDATE_CHECK"] = "0"
    configured_source = getattr(settings, "TRELLUM_SOURCE_URL", "").strip()
    if configured_source:
        # This one public, validated value is safe to expose to report code.
        # Keep it explicit: broadening the TRELLUM_* allowlist would leak
        # portal credentials. Omitting it preserves a runner image's baked
        # exact-source URL.
        from apps.core.version import source_url

        env["TRELLUM_SOURCE_URL"] = source_url()
    if extra:
        env.update(extra)
    return env


def _tmp_root() -> Path:
    p = Path(settings.DATA_DIR) / "tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ── Memory ───────────────────────────────────────────────────────────────────
# Report builds are the hungry part of this product, and until now the only
# backpressure was the kernel OOM killer — which picks a victim by its own
# heuristics, so a runaway build could get a *different tenant's* build killed
# and recorded as that innocent report's failure. Three pieces fix that:
#
#   limit     every build gets TRELLUM_DEFAULT_JOB_MEMORY_MB (an operator
#             setting; report.yaml carries no sandbox limits)
#   admit     a runner hosts a build only if its budget still has room
#   cap       RLIMIT_AS turns runaway allocation into a MemoryError inside the
#             offending process, with a traceback its own author can act on
#
# Note what the cap actually limits: RLIMIT_AS is *address space*, which for a
# pandas workload runs well above resident memory (allocator arenas, mapped
# libraries, thread stacks). So the limit is used verbatim for
# packing decisions, and the hard cap is set a headroom multiple above it — a
# safety net that catches genuine runaways without failing healthy builds that
# merely map a lot of address space.


def _memory_limit_preexec(limit_bytes: int):
    """preexec_fn applying RLIMIT_AS to the child. POSIX only."""
    import resource

    def _apply():
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))

    return _apply


def read_peak_rss_mb(pid: int) -> int | None:
    """Peak resident memory of a live process, in MB (Linux and Windows).

    Must be sampled while the process is alive: once it is reaped the kernel
    has dropped its mm and ``VmHWM`` is gone. On Windows the equivalent
    high-water mark is ``PeakWorkingSetSize``. Enforcement (RLIMIT_AS)
    remains POSIX-only either way — this is measurement, not a cap.
    """
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) // 1024  # kB -> MB
    except (OSError, ValueError, IndexError):
        pass
    if sys.platform == "win32":
        return _read_peak_working_set_mb(pid)
    return None


def read_process_tree_peak_rss_mb(pid: int) -> int | None:
    """Largest observed process RSS high-water mark in a direct build tree.

    A log supervisor is now the process leader, so measuring only its PID
    misses the report's allocations. Keep the existing per-process peak
    metric; summing historical peaks would count allocations that did not
    coexist. Windows Job processes and Docker supply their own sampler.
    """
    pending = [pid]
    seen = set()
    peak = None
    # Bound procfs work even when an unsandboxed build creates many tasks.
    budget = 4096
    while pending and budget:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        budget -= 1
        observed = read_peak_rss_mb(current)
        if observed is not None:
            peak = max(peak or 0, observed)
        if not sys.platform.startswith("linux"):
            continue
        try:
            with os.scandir(f"/proc/{current}/task") as tasks:
                for task in tasks:
                    if not budget:
                        break
                    budget -= 1
                    try:
                        with open(f"{task.path}/children", encoding="ascii") as fh:
                            children = fh.read(65537)
                        if len(children) > 65536:
                            continue
                        for child in children.split():
                            if len(pending) >= budget:
                                break
                            child_pid = int(child)
                            if child_pid not in seen:
                                pending.append(child_pid)
                    except (OSError, ValueError):
                        continue
        except OSError:
            continue
    return peak


def _read_peak_working_set_mb(pid: int) -> int | None:
    """Windows: PeakWorkingSetSize via GetProcessMemoryInfo (psapi)."""
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            ok = psapi.GetProcessMemoryInfo(
                handle, ctypes.byref(counters), counters.cb
            )
            if not ok:
                return None
            return int(counters.PeakWorkingSetSize) // (1024 * 1024)
        finally:
            kernel32.CloseHandle(handle)
    except OSError:
        return None


def build_cmd_flags(cache_mode: str, production: bool) -> list[str]:
    """The trellum.run flags for a build, shared by the in-process and
    sandboxed spawn paths. Returns everything after ``trellum.run <dir>``."""
    flags = ["--no-serve"]
    if cache_mode == "debug":
        flags.append("--debug")
        cache_mode = "normal"
    elif cache_mode == "debug-fresh":
        flags += ["--debug", "--no-cache"]
        cache_mode = "normal"
    if cache_mode == "fresh":
        flags.append("--no-cache")
    elif cache_mode == "force":
        flags.append("--force-cache")
    if production:
        flags.append("--production")
    return flags


def live_log_dir(run_id) -> Path:
    return _tmp_root() / "runs" / str(run_id)


def read_tail(path: str | Path, max_bytes: int = 50_000) -> str:
    try:
        size = os.path.getsize(path)
        with open(path, encoding="utf-8", errors="replace") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            return f.read()
    except (OSError, ValueError):
        return ""


@dataclass
class RunningProc:
    run_id: object
    slug: str
    studio_id: int
    process: subprocess.Popen
    started_at: datetime
    stdout_path: str
    stderr_path: str
    run_dir: str
    output_dir: str
    timeout_seconds: int = 3600
    report_id: int | None = None
    run_created_at: datetime | None = None
    publication_admitted: bool = False
    failure_status_attempted: bool = False
    published_output_dir: str = ""
    diagnostics_path: str = ""
    output_published: bool = False
    remote_published: bool = False
    publication_error: str = ""
    publication_elapsed_ms: int | None = None
    process_group_id: int | None = None
    sigterm_at: datetime | None = None
    timed_out: bool = False
    user_stopped: bool = False
    extra_env: dict = field(default_factory=dict)
    memory_limit_mb: int = 0
    memory_cap_mb: int | None = None
    memory_cap_kind: str = "none"
    peak_memory_mb: int | None = None
    ai_broker: object | None = field(default=None, repr=False)


class PublicationDeclined(Exception):
    """The attempt lost authority before changing the served output."""

    def __init__(self, status, cause):
        super().__init__(cause)
        self.status = status
        self.cause = cause


class LaunchDeclined(Exception):
    """Setup finished after a stop request or loss of the starting claim."""


def _lock_start_claim(claim: Run, worker_id: str):
    """Lock a pre-launch attempt without changing or reacquiring its claim."""
    from apps.reports.models import Report

    if claim.status not in (Run.QUEUED, Run.STARTING) or claim.worker_id not in ("", worker_id):
        return None, None
    report = Report.objects.select_for_update(of=("self",)).select_related("studio__org").filter(
        pk=claim.report_id, studio_id=claim.studio_id,
    ).first()
    if report is None:
        return None, None
    run = Run.objects.select_for_update().filter(
        pk=claim.pk, report_id=claim.report_id, studio_id=claim.studio_id, slug=claim.slug,
        created_at=claim.created_at, worker_id=claim.worker_id, status=claim.status,
    ).exclude(diagnostics__contains={"cause": "worker_outcome_unconfirmed"}).first()
    return report, run

def _close_ai_broker(broker):
    if broker is not None:
        try:
            broker.close()
        except Exception:
            # Cleanup must not prevent termination or monitoring other runs.
            # The socket directory is tenant-writable; do not log its contents.
            logger.warning("Report AI broker cleanup failed")


class Executor:
    """Owns the report subprocesses of one runner."""

    def __init__(
        self,
        worker_id: str,
        max_concurrent: int = 3,
        default_timeout: int = 3600,
        memory_budget_mb: int = 0,
    ):
        self.worker_id = worker_id
        self.max_concurrent = max_concurrent
        self.default_timeout = default_timeout
        #: Total build memory this runner will host at once (MB).
        #: 0 disables budget accounting and leaves only the count ceiling.
        self.memory_budget_mb = memory_budget_mb
        self._procs: dict[object, RunningProc] = {}
        self._sandbox: DockerSandbox | None = None

    def _get_sandbox(self) -> DockerSandbox:
        if self._sandbox is None:
            self._sandbox = DockerSandbox()
        return self._sandbox

    def _log_context(self, proc: RunningProc) -> dict:
        return {
            "run_id": str(proc.run_id), "worker_id": self.worker_id,
            "report_slug": proc.slug, "studio": str(proc.studio_id),
            "memory_allocation_mb": proc.memory_limit_mb,
            "memory_cap_mb": proc.memory_cap_mb, "memory_cap_kind": proc.memory_cap_kind,
            "peak_memory_mb": proc.peak_memory_mb, "timeout_seconds": proc.timeout_seconds,
            "container_id": getattr(proc.process, "container_id", ""),
        }

    # ── capacity ─────────────────────────────────────────────────────────
    @property
    def running_count(self) -> int:
        return len(self._procs)

    @property
    def has_capacity(self) -> bool:
        return self.running_count < self.max_concurrent

    @property
    def reserved_memory_mb(self) -> int:
        """Memory already promised to in-flight builds."""
        return sum(p.memory_limit_mb for p in self._procs.values())

    def memory_for(self, run: Run) -> int:  # noqa: ARG002 - one limit for every run
        """Memory limit for this run, in MB: the runner's configured default."""
        return settings.TRELLUM_DEFAULT_JOB_MEMORY_MB

    def can_admit(self, memory_mb: int) -> bool:
        """Is there room for one more build of this size?

        Count ceiling and memory budget both apply. A build larger than the
        whole budget is not silently starved here — the claim loop refuses it
        outright with an explanation, since no amount of waiting would help.
        """
        if not self.has_capacity:
            return False
        if self.memory_budget_mb <= 0:
            return True
        return self.reserved_memory_mb + memory_mb <= self.memory_budget_mb

    def exceeds_budget(self, memory_mb: int) -> bool:
        """True when this build could never fit, however empty the runner."""
        return self.memory_budget_mb > 0 and memory_mb > self.memory_budget_mb

    # ── spawn ────────────────────────────────────────────────────────────
    @staticmethod
    def _stop_unlaunched(run: Run) -> None:
        from apps.runner.recovery import complete_run

        run.status = Run.STOPPED
        run.finished_at = dj_tz.now()
        run.save(update_fields=["status", "finished_at"])
        complete_run(run, diagnostics={"cause": "cancelled", "transient": False}, termination_confirmed=True)

    def start_run(self, run: Run, extra_env: dict | None = None) -> bool:
        """Spawn the subprocess for a claimed Run (status=starting).

        Any setup failure (missing report dir, disk full, Popen error)
        lands the run in ``error`` and releases the slot — a bad report
        must never jam the queue.
        """
        from apps.reports.quarantine import admission_lock, deny, check_directory, QuarantineBusy
        try:
            with transaction.atomic():
                admission_lock(run.studio_id)
                current_report, current_run = _lock_start_claim(run, self.worker_id)
                if current_run is None:
                    return False
                if current_run.stop_requested:
                    self._stop_unlaunched(current_run)
                    return False
                run = current_run
                run.report = current_report
                run.studio = current_report.studio
                deny(run.studio, run.slug, run.report.slug, (run.report.config or {}).get("slug"))
                check_directory(run.studio, run.studio.reports_dir / run.slug)
                run.status = Run.STARTING
                run.worker_id = self.worker_id
                run.save(update_fields=["status", "worker_id"])
        except QuarantineBusy:
            # No setup has happened. A sync may have acquired the exclusive
            # safety lock after claim committed; put our untouched claim back
            # in the queue rather than stranding it in starting.
            with transaction.atomic():
                _, current = _lock_start_claim(run, self.worker_id)
                if current is None:
                    return False
                if current.stop_requested:
                    self._stop_unlaunched(current)
                elif current.status == Run.STARTING:
                    current.status, current.worker_id = Run.QUEUED, ""
                    current.save(update_fields=["status", "worker_id"])
            return False
        except PermissionDenied:
            self._record_start_failure(run, "Source destination quarantined.", cause="source_quarantined")
            return False
        studio = run.studio
        slug = run.slug
        report_dir = studio.reports_dir / slug
        output_dir = str(studio.output_dir / slug)

        run_dir_base = ""
        log_dir = live_log_dir(run.id)
        stdout_path = str(log_dir / "stdout.log")
        stderr_path = str(log_dir / "stderr.log")
        stdout_fh = stderr_fh = None
        ai_broker = None
        try:
            # Pre-flight: a report whose data sources cannot connect yet is
            # not started -- the run ends with what each source is waiting
            # for, and the report is queued again once a check clears it.
            from apps.datasources.status import WAITING_PREFIX, SourceState, report_blockers
            from apps.datasources.testing import run_state_check

            blockers = []
            for blocker in report_blockers(run.report):
                # A stored failure may be stale: ask again before holding the run.
                if blocker.state == SourceState.FAILING:
                    ok, detail = run_state_check(blocker)
                    if ok:
                        continue
                    blocker.detail = detail
                blockers.append(blocker)
            if blockers:
                message = "\n".join(f"{WAITING_PREFIX}{b.name}': {b.detail}" for b in blockers)
                logger.info(
                    f"blocked {studio}/{slug}: {message.splitlines()[0]}",
                    extra={"run_id": str(run.pk), "studio": str(studio), "report_slug": slug,
                           "worker_id": self.worker_id, "trigger": run.trigger, "reason": "source_blocked"},
                )
                self._record_start_failure(
                    run, message, cause="source_blocked",
                    output_dir=output_dir, blocked_by=[b.name for b in blockers],
                )
                return False

            if not report_dir.is_dir():
                raise FileNotFoundError(f"report directory not found: {report_dir}")

            log_dir.mkdir(parents=True, exist_ok=True)
            stdout_fh = open(stdout_path, "wb")
            stderr_fh = open(stderr_path, "wb")

            # Copy-on-run sandbox (git sync can't affect running jobs),
            # including underscore-prefixed shared-helper siblings so
            # `from reports._shared.x import y` resolves inside the sandbox.
            run_dir_base = tempfile.mkdtemp(prefix=f"run-{slug}-", dir=str(_tmp_root()))
            run_report_dir = os.path.join(run_dir_base, "reports", slug)
            os.makedirs(os.path.dirname(run_report_dir), exist_ok=True)
            safe_copytree(Path(report_dir), Path(run_report_dir), root=studio.project_root)
            reports_dir = studio.reports_dir
            for entry in os.listdir(reports_dir):
                if entry.startswith("_") and (reports_dir / entry).is_dir():
                    safe_copytree(
                        reports_dir / entry, Path(run_dir_base) / "reports" / entry,
                        root=studio.project_root,
                    )
            # Project-root config the framework reads DURING the build: a
            # metrics.yaml claim expands at build time (an unstaged one fails
            # validation with metric-undefined), and events.yaml drives chart
            # annotation overlays. The sandbox project root is run_dir_base,
            # so these have to travel there or the build never sees them.
            for name in PROJECT_ROOT_BUILD_FILES:
                src_file = studio.project_root / name
                if src_file.is_file():
                    safe_copyfile(src_file, Path(run_dir_base) / name, root=studio.project_root)

            timeout = self.default_timeout
            if run.recovery_id:
                import math

                remaining = math.ceil((run.recovery.expires_at - dj_tz.now()).total_seconds())
                if remaining <= 0:
                    raise TimeoutError("recovery chain expired before process start")
                timeout = min(timeout, remaining)

            # Materialize the studio's data sources: config.yaml for the
            # framework + decrypted TRELLUM_DS_* credentials for the child env.
            from apps.datasources.materialize import materialize, shared_read_paths

            ds_env = materialize(studio, report=run.report)
            if extra_env:
                ds_env.update(extra_env)

            published_output_dir = output_dir
            output_dir = str(studio.output_dir / f".build-{run.pk}")
            os.makedirs(output_dir, exist_ok=True)
            flags = build_cmd_flags(run.cache_mode, production=not settings.DEBUG)
            flags += ["--output", output_dir]
            memory_mb = self.memory_for(run)
            sandbox_kind = sandbox_mode()
            memory_cap_mb = None
            memory_cap_kind = "none (Windows)" if os.name == "nt" else "none (enforcement disabled)"
            if sandbox_kind == "docker":
                memory_cap_mb = max(256, int(memory_mb * settings.TRELLUM_JOB_MEMORY_HEADROOM))
                memory_cap_kind = "container"
            elif os.name != "nt" and settings.TRELLUM_JOB_MEMORY_ENFORCE:
                memory_cap_mb = int(memory_mb * settings.TRELLUM_JOB_MEMORY_HEADROOM)
                memory_cap_kind = "address space (RLIMIT_AS)"
            env = child_env(studio, ds_env)
            if hasattr(socket, "AF_UNIX"):
                from apps.runner.ai_broker import AIBroker

                ai_broker = AIBroker(run, log_dir).start()
                env.update(ai_broker.child_env)
            diagnostics_path = str(log_dir / "diagnostics.json")
            env["TRELLUM_DIAGNOSTICS_PATH"] = diagnostics_path
            start_context = {
                "run_id": str(run.pk), "studio": str(studio), "report_slug": slug,
                "worker_id": self.worker_id, "trigger": run.trigger,
                "memory_allocation_mb": memory_mb, "memory_cap_mb": memory_cap_mb,
                "memory_cap_kind": memory_cap_kind, "timeout_seconds": timeout,
                "sandbox_mode": sandbox_kind,
            }

            from apps.reports.source_summary import begin_attempt

            # Setup ran outside the transaction. Recheck before starting a
            # child, and commit a pre-launch stop while the claim is locked.
            with transaction.atomic():
                _, current = _lock_start_claim(run, self.worker_id)
                can_launch = current is not None and not current.stop_requested
                if can_launch:
                    begin_attempt(run.report_id, run.pk)
                elif current is not None:
                    self._stop_unlaunched(current)
            if not can_launch:
                raise LaunchDeclined

            if sandbox_kind == "docker":
                # The container appends to the same log files (via its shell
                # redirect), so the web tail is unchanged — close our handles.
                stdout_fh.close()
                stderr_fh.close()
                stdout_fh = stderr_fh = None
                logger.info(
                    f"start {studio}/{slug} ({memory_mb} MB, sandbox): "
                    f"trellum.run {run_report_dir} {' '.join(flags)}",
                    extra=start_context,
                )
                proc = self._get_sandbox().start(
                    run=run,
                    cmd_flags=flags,
                    run_report_dir=run_report_dir,
                    run_dir_base=run_dir_base,
                    log_dir=str(log_dir),
                    output_dir=output_dir,
                    project_root=studio.project_root,
                    extra_ro_paths=shared_read_paths(studio),
                    env=env,
                    stdout_path=stdout_path,
                    stderr_path=stderr_path,
                    memory_mb=memory_mb,
                    cpus=settings.TRELLUM_SANDBOX_CPUS,
                )
            else:
                cmd = [sys.executable, "-m", "trellum.run", run_report_dir, *flags]
                logger.info(
                    f"start {studio}/{slug} ({memory_mb} MB, UNSANDBOXED): {' '.join(cmd)}",
                    extra=start_context,
                )
                # preexec_fn is POSIX-only; on Windows dev machines the cap is
                # simply absent and the timeout ladder remains the only guard.
                popen_extra = {}
                if os.name != "nt":
                    popen_extra["start_new_session"] = True
                if os.name != "nt" and settings.TRELLUM_JOB_MEMORY_ENFORCE:
                    cap_bytes = memory_cap_mb * 1024 * 1024
                    popen_extra["preexec_fn"] = _memory_limit_preexec(cap_bytes)

                spawn = subprocess.Popen
                if os.name == "nt":
                    from apps.runner.windows_job import WindowsJobProcess

                    spawn = WindowsJobProcess
                proc = spawn(cmd, cwd=str(settings.BASE_DIR), env=env,
                             stdout=stdout_fh, stderr=stderr_fh, **popen_extra)
                stdout_fh.close()
                stderr_fh.close()
                stdout_fh = stderr_fh = None

            now = dj_tz.now()
            self._procs[run.id] = RunningProc(
                run_id=run.id,
                slug=slug,
                studio_id=studio.pk,
                process=proc,
                started_at=now,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                run_dir=run_dir_base,
                output_dir=output_dir,
                timeout_seconds=timeout,
                report_id=run.report_id,
                run_created_at=run.created_at,
                published_output_dir=published_output_dir,
                diagnostics_path=diagnostics_path,
                ai_broker=ai_broker,
                process_group_id=(proc.pid if os.name != "nt" and sandbox_kind != "docker" else None),
                memory_limit_mb=memory_mb,
                memory_cap_mb=memory_cap_mb,
                memory_cap_kind=memory_cap_kind,
            )
            Run.objects.filter(
                pk=run.pk, status=Run.STARTING, worker_id=self.worker_id,
                report_id=run.report_id, studio_id=run.studio_id, slug=run.slug,
                created_at=run.created_at,
            ).exclude(diagnostics__contains={"cause": "worker_outcome_unconfirmed"}).update(
                status=Run.RUNNING,
                pid=proc.pid,  # None for sandboxed runs (containers have no host pid)
                container_id=getattr(proc, "container_id", ""),
                started_at=now,
                log_dir=str(log_dir),
                worker_id=self.worker_id,
                memory_limit_mb=memory_mb,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            if run.pk in self._procs:
                # A child already exists. Retain ownership when recording its
                # start failed; the monitor will commit completion after DB recovery.
                logger.exception("Could not persist subprocess start; retaining process ownership")
                return True
            _close_ai_broker(ai_broker)
            for fh in (stdout_fh, stderr_fh):
                if fh is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass
            shutil.rmtree(log_dir, ignore_errors=True)
            if run_dir_base:
                shutil.rmtree(run_dir_base, ignore_errors=True)
            if output_dir != str(studio.output_dir / slug):
                shutil.rmtree(output_dir, ignore_errors=True)
            if isinstance(exc, LaunchDeclined):
                return False
            logger.exception(
                f"start failed: {studio}/{slug}: {type(exc).__name__}: {exc}",
                extra={"run_id": str(run.pk), "studio": str(studio), "report_slug": slug,
                       "worker_id": self.worker_id, "trigger": run.trigger, "reason": "start_failed"},
            )
            from apps.reports.source_summary import finish_attempt

            finish_attempt(run.report_id, run.pk, Run.ERROR)
            self._record_start_failure(
                run, f"start_failed: {type(exc).__name__}: {exc}",
                output_dir=str(studio.output_dir / slug),
            )
            return False

    def _record_start_failure(
        self, run: Run, message: str, *, cause="start_failed", output_dir="", blocked_by=(),
    ) -> None:
        from apps.runner.recovery import complete_run

        with transaction.atomic():
            report, current = _lock_start_claim(run, self.worker_id)
            if current is None:
                return
            if current.stop_requested:
                self._stop_unlaunched(current)
                return
            current.status = Run.ERROR
            if output_dir and report.slug == current.slug and not self._report_has_newer_success(current):
                self._write_error(output_dir, message, blocked_by=blocked_by)
            current.started_at = current.finished_at = dj_tz.now()
            current.stderr_tail = message
            current.worker_id = self.worker_id
            current.save(update_fields=["status", "started_at", "finished_at", "stderr_tail", "worker_id"])
            complete_run(current, diagnostics={"cause": cause, "transient": False}, termination_confirmed=True)

    # ── monitor ──────────────────────────────────────────────────────────
    def tick(self) -> None:
        """One monitor pass: stop requests, timeouts, completions."""
        if not self._procs:
            return

        try:
            stop_ids = set(
                Run.objects.filter(pk__in=self._procs.keys(), stop_requested=True).values_list(
                    "pk", flat=True
                )
            )
        except DatabaseError:
            # The local execution deadline still applies during a DB outage.
            logger.exception("Cannot read stop requests; enforcing local build deadlines")
            stop_ids = set()
        now = datetime.now(dt_tz.utc)
        finished: list[tuple[RunningProc, int]] = []
        for run_id, proc in list(self._procs.items()):
            try:
                self._persist_diagnostics(proc)
            except DatabaseError:
                logger.exception("Cannot persist progress; enforcing local build deadline")
            ret = proc.process.poll()
            if ret is not None:
                _close_ai_broker(proc.ai_broker)
                finished.append((proc, ret))
                continue

            # Sample peak memory while the process is alive. Direct runs must
            # include the report behind its log supervisor; Windows Jobs and
            # sandboxes expose their sampler through the process facade.
            sampler = getattr(proc.process, "peak_rss_mb", None)
            observed = sampler() if sampler else read_process_tree_peak_rss_mb(proc.process.pid)
            if observed is not None and observed > (proc.peak_memory_mb or 0):
                proc.peak_memory_mb = observed

            if run_id in stop_ids and proc.sigterm_at is None:
                proc.user_stopped = True
                self._send_sigterm(proc, now, reason="stop requested")
            else:
                elapsed = (now - _aware(proc.started_at)).total_seconds()
                if proc.sigterm_at is None and elapsed > proc.timeout_seconds:
                    proc.timed_out = True
                    logger.warning(
                        f"{proc.slug} exceeded {proc.timeout_seconds}s, "
                        f"sending SIGTERM (5s grace)",
                        extra={**self._log_context(proc), "reason": "timeout"},
                    )
                    self._send_sigterm(proc, now, reason="timeout")
                elif proc.sigterm_at is not None:
                    if (now - proc.sigterm_at).total_seconds() > 5:
                        logger.warning(
                            f"{proc.slug} did not exit after SIGTERM, sending SIGKILL",
                            extra={**self._log_context(proc), "signal": "SIGKILL",
                                   "reason": "timeout" if proc.timed_out else "stop_requested"},
                        )
                        try:
                            self._signal_process_tree(proc, _KILL_SIGNAL)
                        except OSError:
                            pass

        for proc, exit_code in finished:
            # Retain the exited process until terminal state and retry intent
            # commit. A database outage must not strand an active run.
            if self._record_completion(proc, exit_code) is not False:
                del self._procs[proc.run_id]

    def _send_sigterm(self, proc: RunningProc, now: datetime, reason: str) -> None:
        logger.warning(
            f"Sending SIGTERM to {proc.slug}: {reason}",
            extra={**self._log_context(proc), "reason": reason, "signal": "SIGTERM"},
        )
        _close_ai_broker(proc.ai_broker)
        try:
            self._signal_process_tree(proc, signal.SIGTERM)
            proc.sigterm_at = now
        except OSError:
            pass

    @staticmethod
    def _diagnostics(proc: RunningProc) -> dict:
        from trellum.diagnostics import read_diagnostics

        evidence = read_diagnostics(proc.diagnostics_path) if proc.diagnostics_path else {}
        return {**evidence, "timeout_seconds": proc.timeout_seconds}

    def _attempt(self, proc: RunningProc):
        return Run.objects.filter(
            pk=proc.run_id, report_id=proc.report_id, studio_id=proc.studio_id,
            slug=proc.slug, created_at=proc.run_created_at, worker_id=self.worker_id,
            status__in=(Run.STARTING, Run.RUNNING),
        )

    def _lock_attempt(self, proc: RunningProc):
        from apps.reports.models import Report

        report = Report.objects.select_for_update().filter(pk=proc.report_id).first()
        if report is None:
            return None, None
        return report, self._attempt(proc).select_for_update().first()

    def _persist_diagnostics(self, proc: RunningProc) -> None:
        # Keep server-side publication and stale-owner evidence across ticks.
        self._attempt(proc).exclude(diagnostics__has_key="portal_publication").exclude(
            diagnostics__contains={"cause": "worker_outcome_unconfirmed"},
        ).exclude(
            diagnostics__contains={"cause": "process_termination_unconfirmed"},
        ).update(diagnostics=self._diagnostics(proc))

    @staticmethod
    def _report_has_newer_success(run):
        return Run.objects.filter(
            studio_id=run.studio_id, slug=run.slug, status=Run.SUCCESS,
            created_at__gt=run.created_at,
        ).exists()

    def _authorize_publication(self, proc, diagnostics, *, staging=False, error_status=False):
        from apps.reports.quarantine import admission_lock, deny

        with transaction.atomic():
            admission_lock(proc.studio_id)
            report, run = self._lock_attempt(proc)
            if run is None:
                raise PublicationDeclined(None, "attempt_no_longer_current")
            if run.stop_requested or proc.user_stopped:
                raise PublicationDeclined(Run.STOPPED, "cancelled")
            if (run.diagnostics or {}).get("cause") == "worker_outcome_unconfirmed":
                raise PublicationDeclined(Run.ERROR, "worker_outcome_unconfirmed")
            current = run.diagnostics or {}
            if current.get("portal_publication") == "committing":
                raise PublicationDeclined(Run.ERROR, "publication_outcome_unconfirmed")
            if (report.studio_id != proc.studio_id or report.slug != proc.slug
                    or self._report_has_newer_success(run)):
                raise PublicationDeclined(Run.ERROR, "attempt_no_longer_current")
            try:
                deny(run.studio, proc.slug, report.slug, (report.config or {}).get("slug"))
            except PermissionDenied as exc:
                raise PublicationDeclined(Run.STOPPED, "source_quarantined") from exc
            if run.recovery_id and not error_status:
                from apps.runner.recovery import replay_safe

                if (report.disabled or not report.present_in_scan
                        or report.refresh_suspended_at is not None or not replay_safe(report)
                        or run.recovery.state != "running" or run.recovery.current_run_id != run.pk
                        or dj_tz.now() >= run.recovery.expires_at):
                    raise PublicationDeclined(Run.STOPPED, "recovery_no_longer_allowed")
            evidence = {**diagnostics, "stage": "publish", "state": "active",
                        "portal_publication": "staging" if staging else "committing",
                        "transient": False, "unknown_write_outcome": True}
            run.diagnostics = evidence
            run.save(update_fields=["diagnostics"])
        if not staging:
            proc.publication_admitted = True

    @staticmethod
    def _signal_process_tree(proc: RunningProc, sig) -> None:
        if proc.process_group_id is not None:
            try:
                os.killpg(proc.process_group_id, sig)
                return
            except ProcessLookupError:
                pass
        if sig == getattr(signal, "SIGKILL", 9):
            proc.process.kill()
        else:
            proc.process.send_signal(sig)

    @staticmethod
    def _termination_confirmed(proc: RunningProc) -> bool:
        try:
            confirmation = getattr(proc.process, "termination_confirmed", None)
        except OSError:
            confirmation = False
        if confirmation is not None:
            if confirmation:
                return True
            # An exited leader can leave work in its managed tree. Terminate
            # the tree and check it again on the next monitor pass.
            try:
                proc.process.kill()
            except OSError:
                pass
            return False
        if proc.process_group_id is None:
            # A Windows direct child may have spawned surviving descendants.
            return False
        try:
            os.killpg(proc.process_group_id, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        # Reap descendants even when their parent exited before its deadline.
        # Do not admit replacement work until a later tick confirms exit.
        try:
            os.killpg(proc.process_group_id, _KILL_SIGNAL)
        except OSError:
            pass
        return False

    def _record_completion(self, proc: RunningProc, exit_code: int) -> bool | None:
        from apps.core import storage
        from apps.reports.quarantine import QuarantineBusy

        now = dj_tz.now()
        stdout = read_tail(proc.stdout_path)
        stderr = read_tail(proc.stderr_path)

        status = Run.SUCCESS if exit_code == 0 else Run.ERROR
        if os.name != "nt" and exit_code in (-signal.SIGTERM, 128 + signal.SIGTERM):
            status = Run.STOPPED
        # Our own intent beats exit-code archaeology.
        if proc.timed_out:
            status = Run.TIMEOUT
        elif proc.user_stopped:
            status = Run.STOPPED
        elif os.name == "nt" and proc.sigterm_at is not None and status == Run.ERROR:
            status = Run.STOPPED

        # Docker's OOMKilled flag is authoritative, unlike the exit code.
        if getattr(proc.process, "oom_killed", False):
            status = Run.OOM_KILLED

        run = self._attempt(proc).first()
        duration = (now - _aware(proc.started_at)).total_seconds()
        diagnostics = self._diagnostics(proc)
        termination_confirmed = self._termination_confirmed(proc)
        if not termination_confirmed:
            # An exited leader may still have descendants. Keep ownership of
            # its resources until we confirm the entire process stopped.
            if run is not None:
                evidence = {**diagnostics, "cause": "process_termination_unconfirmed",
                            "transient": False, "recovery": {
                                "state": "unconfirmed", "reason": "process_termination_unconfirmed",
                                "attempt": run.recovery_attempt or 0, "due_at": None,
                            }}
                self._attempt(proc).exclude(diagnostics__has_key="portal_publication").exclude(
                    diagnostics__contains={"cause": "worker_outcome_unconfirmed"},
                ).update(diagnostics=evidence, termination_confirmed=False)
            return False
        if run is None:
            self._cleanup(proc)
            return
        if proc.output_published or proc.remote_published:
            status = Run.SUCCESS
        elif run.stop_requested and not proc.publication_admitted:
            status = Run.STOPPED

        suppress_error_status = False
        if (run.diagnostics or {}).get("cause") == "worker_outcome_unconfirmed" and not proc.publication_admitted:
            status = Run.STOPPED if run.stop_requested else Run.ERROR
            diagnostics = run.diagnostics
            suppress_error_status = True
        if proc.publication_error:
            status = Run.ERROR
            stderr += f"\n{proc.publication_error}"
            diagnostics.update(stage="publish", state="failed", cause="publication_failed",
                               transient=False, unknown_write_outcome=True)

        publication_started = None
        if status == Run.SUCCESS and not proc.output_published:
            publication_started = time.monotonic()
            remote = storage.is_remote()
            try:
                if remote and not proc.remote_published:
                    self._authorize_publication(proc, diagnostics, staging=True)
                    storage.publish_build(
                        run.studio, proc.slug, proc.output_dir, run.pk,
                        before_activate=lambda: self._authorize_publication(proc, diagnostics),
                    )
                    proc.remote_published = True
                elif not proc.publication_admitted:
                    self._authorize_publication(proc, diagnostics)
                if proc.published_output_dir:
                    _promote_output(proc.output_dir, proc.published_output_dir)
                proc.output_published = True
            except PublicationDeclined as exc:
                if exc.status is None:
                    self._cleanup(proc)
                    return
                status = exc.status
                if exc.cause == "publication_outcome_unconfirmed":
                    diagnostics.update(stage="publish", state="failed", unknown_write_outcome=True)
                diagnostics.update(cause=exc.cause, transient=False)
                suppress_error_status = True
            except QuarantineBusy:
                return False
            except DatabaseError:
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced as run failure
                status = Run.ERROR
                prefix = "publish to object storage failed" if remote and not proc.remote_published else "local publication failed"
                proc.publication_error = f"{prefix}: {type(exc).__name__}: {exc}"
                logger.error(proc.publication_error, extra=self._log_context(proc))
                stderr += f"\n{proc.publication_error}"
                diagnostics.update(stage="publish", state="failed", cause="publication_failed",
                                   transient=False, unknown_write_outcome=True)

        if publication_started is not None:
            proc.publication_elapsed_ms = min(14_400_000, int((time.monotonic() - publication_started) * 1000))
        if proc.publication_elapsed_ms is not None:
            diagnostics["timings"] = [
                *diagnostics.get("timings", [])[-15:],
                {"stage": "publish", "elapsed_ms": proc.publication_elapsed_ms},
            ]
        if proc.output_published:
            diagnostics.update(stage="publish", state="completed", unknown_write_outcome=False)

        diagnosis = ""
        if status == Run.OOM_KILLED:
            diagnosis = f"CONTAINER OOM: Docker reported an out-of-memory kill. {_memory_note(proc)}"
        elif status == Run.TIMEOUT:
            diagnosis = f"TIMEOUT: exceeded {proc.timeout_seconds}s and was killed."
        elif status == Run.ERROR and exit_code in (-getattr(signal, "SIGKILL", 9), 128 + 9):
            diagnosis = f"PROCESS KILLED: exit {exit_code} is consistent with SIGKILL; cause unknown. {_memory_note(proc)}"
        elif status == Run.ERROR and "MemoryError" in stderr:
            diagnosis = (
                f"MEMORY ALLOCATION FAILED: Python raised MemoryError; this does not establish that the configured cap caused it. "
                f"{_memory_note(proc)} Reduce peak usage or have the operator adjust TRELLUM_DEFAULT_JOB_MEMORY_MB."
            )
        elif status == Run.ERROR and "Connection closed by Vertica" in stderr:
            diagnosis = (
                "DATABASE CONNECTION ENDED: the Vertica driver reported 'Connection closed by Vertica'; "
                f"the cause is unconfirmed. {_memory_note(proc)}"
            )
        elif status == Run.ERROR and suppress_error_status:
            diagnosis = "BUILD OUTPUT DISCARDED: this attempt no longer owns publication."
        elif status == Run.ERROR:
            diagnosis = (
                "BUILD FAILED: report output could not be published."
                if proc.publication_error
                else f"BUILD FAILED: subprocess exited with code {exit_code}."
            )
        if status == Run.OOM_KILLED:
            diagnostics.update(cause="oom", transient=False)
        elif "MemoryError" in stderr:
            diagnostics.update(cause="memory_allocation_failed", transient=False)
        elif status == Run.STOPPED:
            diagnostics.setdefault("cause", "cancelled")
            diagnostics.update(transient=False)
        elif proc.timed_out:
            diagnostics.update(cause="build_timeout")
        elif exit_code in (-getattr(signal, "SIGKILL", 9), 137):
            diagnostics.update(cause="unknown_kill", transient=False, unknown_write_outcome=True)
        if diagnosis:
            stderr = f"{diagnosis}\n{stderr}" if stderr else diagnosis

        output_dir = proc.published_output_dir or proc.output_dir
        failed = (Run.ERROR, Run.OOM_KILLED, Run.TIMEOUT)
        error_status = status in failed and not (suppress_error_status or proc.publication_error)
        remote = error_status and storage.is_remote()
        if remote and not proc.failure_status_attempted:
            # Keep the admission slot through the shared status write. A
            # newer build may start as soon as the terminal save commits.
            try:
                self._authorize_publication(proc, diagnostics, error_status=True)
            except PublicationDeclined:
                suppress_error_status = True
            except QuarantineBusy:
                return False
            else:
                proc.failure_status_attempted = True
                self._write_error(output_dir, stderr)
                try:
                    storage.publish_meta(run.studio, proc.slug, output_dir)
                except Exception as exc:  # noqa: BLE001 - never mask the run failure
                    logger.warning("publishing failure status for %s: %s", proc.slug, exc,
                                   extra=self._log_context(proc))

        with transaction.atomic():
            report, run = self._lock_attempt(proc)
            if run is not None:
                if not proc.publication_admitted:
                    if (run.diagnostics or {}).get("cause") == "worker_outcome_unconfirmed":
                        status = Run.ERROR
                        diagnostics = run.diagnostics
                        suppress_error_status = True
                    if run.stop_requested:
                        status = Run.STOPPED
                        diagnostics.update(cause="cancelled", transient=False)
                if error_status and status in failed and not remote and not suppress_error_status:
                    if report.slug == proc.slug and not self._report_has_newer_success(run):
                        self._write_error(output_dir, stderr)
                    else:
                        suppress_error_status = True
                run.status = status
                run.finished_at = now
                run.exit_code = exit_code
                run.stdout_tail = stdout
                run.stderr_tail = stderr
                run.peak_memory_mb = proc.peak_memory_mb
                run.save(update_fields=[
                    "status", "finished_at", "exit_code", "stdout_tail",
                    "stderr_tail", "peak_memory_mb",
                ])
                from apps.runner.recovery import complete_run

                complete_run(run, diagnostics=diagnostics, termination_confirmed=termination_confirmed)
                if status == Run.SUCCESS:
                    report.last_built_at = now
                    report.data_expired_at = None
                    report.save(update_fields=["last_built_at", "data_expired_at"])

        if run is None:
            self._cleanup(proc)
            return

        # Alert-on-transition / scheduled-delivery bookkeeping must never
        # break the completed build path.
        try:
            from apps.reports.notify import run_finished as notify_run_finished

            notify_run_finished(run)
        except Exception as exc:  # noqa: BLE001 - notifications must not break builds
            logger.exception(f"notify run_finished: {type(exc).__name__}: {exc}")

        # Agentic alert rules watching this report, on success only. Same
        # never-break-a-build guarantee.
        if status == Run.SUCCESS:
            try:
                from apps.alerts.evaluator import evaluate_after_build

                evaluate_after_build(run)
            except Exception as exc:  # noqa: BLE001 - alerts must not break builds
                logger.exception(f"alerts after build: {type(exc).__name__}: {exc}")

        icon = {"success": "✓", "error": "✗", "stopped": "■", "timeout": "⏱", "oom_killed": "💥"}.get(status, "?")
        logger.log(
            logging.ERROR if status in (Run.ERROR, Run.OOM_KILLED, Run.TIMEOUT) else logging.INFO,
            f"{icon} {proc.slug} — {status} in {round(duration, 1)}s (exit {exit_code})",
            extra={
                **self._log_context(proc), "status": status,
                "trigger": run.trigger,
                "duration_seconds": round(duration, 1), "exit_code": exit_code,
            },
        )
        if status in failed:
            for line in (stderr or "").strip().split("\n")[-3:]:
                if line.strip():
                    logger.error(f"{line.strip()[:120]}", extra=self._log_context(proc))

        try:
            from apps.reports.source_summary import finish_attempt

            finish_attempt(run.report_id, run.pk, status)
        except Exception:
            # The durable operation fence remains for restart repair.
            logger.exception("source summary completion enqueue failed")

        # A build that died may have died on a source. Re-checking the
        # report's sources can take 30 s, so it happens off the tick; the
        # stored error is rewritten when the thread finishes.
        preserve_diagnosis = (
            status == Run.OOM_KILLED
            or "MemoryError" in stderr
            or exit_code in (-getattr(signal, "SIGKILL", 9), 128 + 9)
            or "Connection closed by Vertica" in stderr
        )
        if status == Run.ERROR and exit_code != 0 and not (preserve_diagnosis or suppress_error_status):
            threading.Thread(
                target=self._attribute_failure, args=(run.pk, proc.published_output_dir or proc.output_dir), daemon=True
            ).start()

        self._cleanup(proc)

    @staticmethod
    def _cleanup(proc: RunningProc) -> None:
        _close_ai_broker(proc.ai_broker)
        # Remove the finished sandbox container (no-op for in-process runs).
        cleanup = getattr(proc.process, "cleanup", None)
        if cleanup is not None:
            cleanup()

        # Tails are persisted on the row; the live files and sandbox go away.
        shutil.rmtree(os.path.dirname(proc.stdout_path), ignore_errors=True)
        if proc.run_dir:
            shutil.rmtree(proc.run_dir, ignore_errors=True)

        if proc.published_output_dir:
            shutil.rmtree(proc.output_dir, ignore_errors=True)

    @staticmethod
    def _write_error(output_dir: str, message: str, blocked_by=()) -> None:
        """Surface a failure in _meta.json so the registry/UI can see it.
        ``blocked_by`` names the sources pre-flight refused to start without
        (empty for a failure of the build itself)."""
        try:
            from trellum.meta import write_error, write_meta

            os.makedirs(output_dir, exist_ok=True)
            write_error(output_dir, _error_summary(message))
            write_meta(output_dir, {"blocked_by": list(blocked_by)})
        except Exception:  # pragma: no cover - never mask the real failure
            pass

    def _attribute_failure(self, run_id, output_dir: str) -> None:
        """Worker thread: re-check the failed run's bound sources and, when one
        fails, append it as secondary evidence -- unless a newer run owns the
        report's outcome by then. Repository files the portal does not upload
        have nothing to check."""
        import time

        from django.db import connection

        from apps.datasources.models import INLINE_TYPES
        from apps.datasources.status import effective_fields, report_states
        from apps.datasources.testing import run_state_check

        try:
            run = Run.objects.select_related("report", "studio").get(pk=run_id)
            # ponytail: each check is capped at 10 s, so this can overrun by one
            # check; a per-check budget needs test_datasource to take a timeout.
            deadline = time.monotonic() + 30
            text = ""
            for state in report_states(run.report):
                if state.binding is None or time.monotonic() >= deadline:
                    continue
                fields = effective_fields(state.declaration, state.binding)
                if state.type in INLINE_TYPES and not fields.get("upload"):
                    continue
                ok, detail = run_state_check(state)
                if not ok:
                    text = f"Data source '{state.name}': {detail}"
                    break
            if not text:
                return
            from apps.reports.models import Report

            note = (
                f"Subsequent data source check for '{state.name}' failed: {detail}. "
                "This does not establish the cause of the build failure."
            )
            updated_error = f"{run.stderr_tail}\n\n{note}" if run.stderr_tail else note
            with transaction.atomic():
                report = Report.objects.select_for_update().filter(pk=run.report_id).first()
                if report is None or report.slug != run.slug or self._report_has_newer_success(run):
                    return
                latest = (
                    Run.objects.filter(report_id=run.report_id)
                    .order_by("-created_at").values_list("pk", flat=True).first()
                )
                if latest != run.pk:
                    return
                Run.objects.filter(pk=run.pk).update(stderr_tail=updated_error)
                self._write_error(output_dir, updated_error)
        except Exception as exc:  # noqa: BLE001 - never surface attribution as a crash
            logger.warning(f"attribution skipped for run {run_id}: {type(exc).__name__}: {exc}")
        finally:
            connection.close()

    # ── shutdown ─────────────────────────────────────────────────────────
    def stop_all(self) -> None:
        for proc in self._procs.values():
            proc.user_stopped = True
            self._send_sigterm(proc, datetime.now(dt_tz.utc), reason="worker shutdown")

    def drain(self, timeout: int = 540) -> None:
        """Let running builds finish; SIGTERM whatever remains at deadline."""
        import time as _t

        deadline = _t.time() + timeout
        while _t.time() < deadline:
            self.tick()
            if not self._procs:
                return
            _t.sleep(2)
        n = len(self._procs)
        if n:
            logger.warning(f"Timeout after {timeout}s, stopping {n} remaining jobs")
        self.stop_all()
        _t.sleep(5)
        self.tick()


def _memory_note(proc: RunningProc) -> str:
    """Report the admitted allocation separately from the enforced cap."""
    parts = [
        f"operator allocation {proc.memory_limit_mb} MB via TRELLUM_DEFAULT_JOB_MEMORY_MB"
    ]
    if proc.memory_cap_mb is not None:
        parts.append(f"applied {proc.memory_cap_kind} cap {proc.memory_cap_mb} MB")
    else:
        parts.append("no enforced hard cap")
    parts.append(
        f"observed peak {proc.peak_memory_mb} MB"
        if proc.peak_memory_mb is not None else "observed peak unavailable"
    )
    return f"({', '.join(parts)})." if parts else ""


def _error_summary(message: str, max_chars: int = 500) -> str:
    """Keep the primary diagnosis and final traceback detail for _meta.json."""
    # A later source check is appended to the run row, after the build's own
    # stderr. Keep it out of the bounded summary so the final exception stays.
    secondary = message.find("\n\nSubsequent data source check")
    if secondary >= 0:
        message = message[:secondary]
    if len(message) <= max_chars:
        return message

    first_line, separator, body = message.partition("\n")
    if not separator:
        body = message
    marker = "\n...\n"
    head = first_line[: max_chars // 2]
    tail = body[-(max_chars - len(head) - len(marker)) :]
    return f"{head}{marker}{tail}"


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_tz.utc)
    return dt


def _promote_output(staging: str, destination: str) -> None:
    """Publish complete directories, retaining the previous build on failure.

    Linux atomically exchanges existing directories. Other platforms use a
    rename/rollback sequence; readers can briefly see no directory during that
    exchange, but never partially generated output.
    """
    source, target = Path(staging), Path(destination)
    if not target.exists():
        source.rename(target)
        return
    if sys.platform == "linux":
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        exchange = getattr(libc, "renameat2", None)
        if exchange is not None:
            if exchange(-100, os.fsencode(source), -100, os.fsencode(target), 2) == 0:
                # Staging now holds the old successful artifact.
                shutil.rmtree(source, ignore_errors=True)
                return
            error = ctypes.get_errno()
            import errno

            if error not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise OSError(error, os.strerror(error))
    backup = source.with_name(source.name + ".previous")
    target.rename(backup)
    try:
        source.rename(target)
    except BaseException:
        backup.rename(target)
        raise
    shutil.rmtree(backup, ignore_errors=True)
