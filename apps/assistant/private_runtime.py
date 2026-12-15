"""Deployment-owned dependency boundary, deliberately without a config loader.

Tests inject a controller object into these internal callables. Requests, model
arguments, and backend claims cannot install a runtime. Docker deployments
enable private execution by default; operators can toggle it live in Instance
settings or hard-disable it with TRELLUM_ANALYSIS_ENABLED=false.
"""
from django.conf import settings


def deployment_runtime():
    """Return the Docker runtime configured by deployment settings, ignoring the UI toggle."""
    if not getattr(settings, "TRELLUM_ANALYSIS_ENABLED", False):
        return None
    backend = str(getattr(settings, "TRELLUM_ANALYSIS_BACKEND", "") or "").strip().lower()
    if backend != "docker":
        return None
    from apps.runner.analysis_docker import DockerAnalysisRuntime

    image = (
        getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_IMAGE", "")
        or getattr(settings, "TRELLUM_SANDBOX_IMAGE", "")
    )
    if not image:
        return None
    return DockerAnalysisRuntime(
        image=image,
        memory_mb=getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_MEMORY_MB", 512),
        cpus=getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_CPUS", 1.0),
        timeout_s=getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_TIMEOUT_S", 60),
        pids_limit=getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_PIDS_LIMIT", 64),
        deployment_id=getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_DEPLOYMENT_ID", "local-docker-sandbox"),
    )


def instance_enabled() -> bool:
    """Whether Instance settings allows AI workspace private report builds (default True)."""
    try:
        from apps.core.models import InstanceConfig

        return InstanceConfig.load().private_report_builds_enabled is not False
    except Exception:
        return True


def get_runtime():
    rt = deployment_runtime()
    if rt is None or not instance_enabled():
        return None
    return rt


def _config_unavailable() -> tuple[str, str]:
    if not getattr(settings, "TRELLUM_ANALYSIS_ENABLED", False):
        return (
            "disabled",
            "Private report execution is disabled on this deployment "
            "(TRELLUM_ANALYSIS_ENABLED is false); this is a server setting, not full runner capacity.",
        )
    backend = str(getattr(settings, "TRELLUM_ANALYSIS_BACKEND", "") or "").strip().lower()
    if backend != "docker":
        return (
            "backend_unconfigured",
            "Private report execution is unavailable because TRELLUM_ANALYSIS_BACKEND is not set to 'docker'.",
        )
    image = (
        getattr(settings, "TRELLUM_PRIVATE_ANALYSIS_IMAGE", "")
        or getattr(settings, "TRELLUM_SANDBOX_IMAGE", "")
    )
    if not image:
        return (
            "image_unconfigured",
            "Private report execution is unavailable because TRELLUM_PRIVATE_ANALYSIS_IMAGE is not configured.",
        )
    if not instance_enabled():
        return (
            "instance_disabled",
            "Private report building is turned off in Instance settings (/instance/settings); "
            "this is an administrator setting, not full runner capacity.",
        )
    return (
        "runtime_unavailable",
        "Private report execution is unavailable: no private execution runtime is active.",
    )


def live_runner_state() -> dict | None:
    """Summarize live runner private-execution readiness from WorkerHeartbeat.

    Returns None if heartbeats cannot be queried (e.g. outside a migrated DB).
    """
    try:
        from django.db.models import Count, Q
        from apps.runner.models import WorkerHeartbeat

        runners = WorkerHeartbeat.alive().filter(
            role__in=(WorkerHeartbeat.ROLE_ALL, WorkerHeartbeat.ROLE_RUNNER)
        )
        return runners.aggregate(
            runners=Count("pk"),
            ready=Count("pk", filter=Q(private_analysis_mode="docker")),
            off=Count("pk", filter=Q(private_analysis_mode="off")),
            errors=Count("pk", filter=Q(private_analysis_mode="error")),
            unknown=Count("pk", filter=Q(private_analysis_mode__isnull=True)),
        )
    except Exception:
        return None


def runner_mismatch() -> tuple[str, str] | None:
    """Return a specific unavailability reason when live runners confirm no private runtime."""
    state = live_runner_state()
    if not state or not state["runners"] or state["ready"] > 0 or state["unknown"] > 0:
        return None
    if state["errors"] > 0:
        return (
            "runner_error",
            "Private report execution is configured, but live runner preflight failed "
            "(check TRELLUM_PRIVATE_ANALYSIS_IMAGE and Docker access on the worker).",
        )
    if state["off"] > 0:
        return (
            "runner_disabled",
            "Private report execution is enabled on web, but no live runner has it enabled "
            "(set TRELLUM_ANALYSIS_ENABLED=true on the worker/runner service).",
        )
    return None


def availability(*, runtime=None) -> dict:
    """Structured availability status for UI, prompt guidance, and admission diagnostics."""
    rt = runtime if runtime is not None else get_runtime()
    if rt is None:
        reason, message = _config_unavailable()
        return {"available": False, "reason": reason, "message": message}
    if runtime is None:
        from apps.runner.analysis_docker import DockerAnalysisRuntime
        if isinstance(rt, DockerAnalysisRuntime):
            mismatch = runner_mismatch()
            if mismatch is not None:
                return {"available": False, "reason": mismatch[0], "message": mismatch[1]}
    return {"available": True, "reason": "ok", "message": ""}


def unavailable_reason(runtime=None) -> tuple[str, str]:
    """Explain why private execution admission was rejected."""
    if runtime is not None:
        reason = getattr(runtime, "last_prepare_reason", None)
        message = getattr(runtime, "last_prepare_error", None)
        if reason and message:
            return reason, message
        return (
            "runtime_unavailable",
            "Private report execution is unavailable: the configured runtime could not prepare this revision.",
        )
    return _config_unavailable()
