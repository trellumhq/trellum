"""Deployment-owned dependency boundary, deliberately without a config loader.

Tests inject a controller object into these internal callables. Requests, model
arguments, and backend claims cannot install a runtime. Ordinary installations
leave TRELLUM_ANALYSIS_ENABLED=False and therefore return None.
"""
from django.conf import settings


def get_runtime():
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
