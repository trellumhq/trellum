"""One-click workspace runtime selection and fenced, one-shot model qualification."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone

from apps.assistant import llm
from apps.assistant.transport import TransportError
from apps.core.audit import audit, audit_system
from apps.core.form_responses import settings_error
from apps.core.request_access import request_org_access
from .forms import WorkspaceRuntimeForm
from .models import OrgAssistantConfig as Config, WorkspaceRuntimeSwitch as Switch

QUEUED_TTL = timedelta(minutes=3)
RUNNING_TTL = timedelta(seconds=90)
# Existing queued and running jobs always target OpenCode. A new connection
# may have only OpenCode evidence when its administrator first picks Trellum.
QUEUED = {"opencode": "queued", "trellum": "queued_trellum"}
RUNNING = {"opencode": "running", "trellum": "running_trellum"}
LABELS = {"opencode": "OpenCode", "trellum": "Trellum"}


def _target(job):
    if job is not None:
        for choice in QUEUED:
            if job.state in (QUEUED[choice], RUNNING[choice]):
                return choice
    return None


def _pending(job):
    return _target(job) is not None


def _expired(job):
    return timezone.now() - job.changed_at >= (QUEUED_TTL if job.state in QUEUED.values() else RUNNING_TTL)


def _snapshot(cfg, job):
    active = cfg.effective_workspace_runtime if cfg else "trellum"
    pending = _pending(job)
    message = job.message if job else ""
    if pending and _expired(job):
        pending = False
        message = "Compatibility check expired. Select the runtime again to start a new check."
    elif pending and job.provider_revision != (cfg.config_revision or 1):
        pending = False
        message = "The provider settings changed. Select the runtime again to check the saved model."
    return {"active": active, "selected": _target(job) if pending else active, "pending": pending,
            "message": message, "switch_token": str(job.token) if job else "",
            "runtime_revision": (cfg.config_revision or 1) if cfg else 1}


def snapshot(org):
    cfg = Config.objects.filter(org=org).select_related("workspaceruntimeswitch").first()
    return _snapshot(cfg, getattr(cfg, "workspaceruntimeswitch", None))


def _response(request, state, status=200):
    response_data = {"ok": True, **state, "status_url": request.path + "?section=workspace-runtime",
                     "values": {"switch_token": state["switch_token"], "runtime_revision": state["runtime_revision"]}}
    if not state["pending"]:
        from .views import _assistant_check_updates
        cfg = Config.objects.filter(org=request.org).first()
        ready, reason = llm.is_available(request.org, purpose="workspace")
        response_data.update(assistant_ready=ready, assistant_reason=reason, updates=_assistant_check_updates(cfg))
    response = JsonResponse(response_data, status=status)
    response["Cache-Control"] = "private, no-store"
    return response


def status(request):
    return _response(request, snapshot(request.org))


def _record_choice(request, cfg, wanted, *, cached):
    job, _ = Switch.objects.update_or_create(config=cfg, defaults={
        "token": uuid4(), "requester": request.user, "provider_revision": cfg.config_revision or 1,
        "state": "done" if cached else QUEUED[wanted], "changed_at": timezone.now(),
        "message": "Workspace runtime saved." if cached else f"Checking the saved model with {LABELS[wanted]}…",
    })
    audit(request, "assistant.config.update", target=request.org,
          workspace_runtime=wanted, runtime_state=job.state)
    return job


def _current_check(cfg, job):
    return _pending(job) and not _expired(job) and job.provider_revision == (cfg.config_revision or 1)


def first_activation(request, cfg):
    """Only the first enabled save with the explicit checkbox queues a first switch."""
    job = Switch.objects.filter(config=cfg).first()
    if job is not None:
        return _snapshot(cfg, job)
    return _snapshot(cfg, _record_choice(request, cfg, "opencode", cached=False))


def recheck_active(request, cfg, *, force=False):
    """Queue once inside the transaction already holding the saved config lock."""
    if cfg.effective_workspace_runtime != "opencode" or not cfg.enabled:
        return None
    if not force and llm.opencode_ready(llm.LLMConfig.from_config(cfg))[0]:
        return None
    job = Switch.objects.filter(config=cfg).first()
    if not _current_check(cfg, job):
        job = _record_choice(request, cfg, "opencode", cached=False)
    return _snapshot(cfg, job)


@transaction.atomic
def select(request):
    form = WorkspaceRuntimeForm(request.POST)
    if not form.is_valid():
        return settings_error(request, form=form)
    cfg = Config.objects.select_for_update().filter(org=request.org).first()
    if not cfg:
        return settings_error(request, "Save a provider and model before switching runtimes.")
    job = Switch.objects.filter(config=cfg).first()
    posted = form.cleaned_data
    if (posted["runtime_revision"] != (cfg.config_revision or 1)
            or posted["switch_token"] != (job.token if job else None)):
        return settings_error(request, "The saved settings changed. Check the current selection.", status=409)
    wanted = posted["workspace_runtime"]
    config = llm.LLMConfig.from_config(cfg)
    if wanted == "trellum":
        cached = (not cfg.enabled or cfg.effective_workspace_runtime == wanted
                  or llm.availability_for_config(cfg, "chat")[0])
    else:
        cached = llm.opencode_ready(config)[0]
    if not cached and not cfg.enabled:
        return settings_error(request, "Enable the AI connection before checking a model with OpenCode.")
    if not cached and _current_check(cfg, job) and _target(job) == wanted:
        state = _snapshot(cfg, job)
    else:
        job = _record_choice(request, cfg, wanted, cached=cached)
        if cached:
            cfg.workspace_runtime = wanted
            cfg.save(update_fields=["workspace_runtime"])
        state = _snapshot(cfg, job)
    return _response(request, state, status=202 if state["pending"] else 200)


def _authorized(job, cfg):
    actor = job.requester
    return bool(actor and actor.is_active and request_org_access(SimpleNamespace(user=actor), cfg.org).is_org_admin)


def _check_native(config, org, actor, before_step):
    """Run the standard Trellum connection check under the switch's lease and budget."""
    from dataclasses import replace

    from apps.assistant import budget

    config = replace(config, workspace_runtime="trellum", reasoning_effort="")
    llm._validate_credentials(config)
    if config.budgeted and config.price() is None:
        raise TransportError("budget", "Set model prices before testing Trellum with a spending limit.")
    metering_failed = False

    def authorize():
        before_step()
        if metering_failed:
            raise TransportError("budget", "The model omitted the usage needed for spending limits.")
        allowed, reason = budget.precheck(org, actor, qualifying=True)
        if not allowed:
            raise TransportError("budget", reason)

    def record(usage):
        nonlocal metering_failed
        charge = llm._normalized_cost(config, usage)
        if charge is not None:
            budget.record(org, actor, charge)
        if config.budgeted and (not usage or not usage["output_tokens"] or not any(
                usage[key] for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))):
            metering_failed = True
            raise TransportError("budget", "The model omitted the usage needed for spending limits.")

    result = llm.check_connection(config, timeout=45.0, before_step=authorize, on_usage=record)
    if config.budgeted and (metering_failed or not result["checks"]["usage"]["ok"]):
        return {"ok": False, "message": "Trellum needs usage from this model to enforce spending limits."}
    return result


def process_next(*, pools=None, shutdown=None):
    if shutdown is not None and shutdown.is_set():
        return False
    candidate = Switch.objects.filter(state__in=QUEUED.values()).order_by("changed_at").values_list("config_id", "token").first()
    if candidate is None:
        return False
    pk, token = candidate
    with transaction.atomic():
        cfg = Config.objects.select_for_update().select_related("org").filter(pk=pk).first()
        job = Switch.objects.select_related("requester").filter(config_id=pk, token=token, state__in=QUEUED.values()).first()
        if not cfg or not job:
            return False
        if not cfg.enabled or _expired(job) or job.provider_revision != (cfg.config_revision or 1) or not _authorized(job, cfg):
            job.state, job.message = "failed", "The check expired or the saved settings or administrator access changed."
            job.save(update_fields=["state", "message"])
            return True
        config = llm.LLMConfig.from_config(cfg)
        wanted = _target(job)
        job.state, job.changed_at = RUNNING[wanted], timezone.now()
        job.save(update_fields=["state", "changed_at"])

    def still_authorized(current_job, current_cfg):
        if not current_cfg.enabled or _expired(current_job) or not _authorized(current_job, current_cfg):
            return False
        current = llm.LLMConfig.from_config(current_cfg)
        return (llm._connection_identity(current, runtime=wanted) == llm._connection_identity(config, runtime=wanted)
                and current.budgeted == config.budgeted and current.price() == config.price())

    def before_step():
        current_job = Switch.objects.select_related("config__org", "requester").filter(
            config_id=pk, token=token, state=RUNNING[wanted]).first()
        if ((shutdown is not None and shutdown.is_set()) or not current_job
                or not still_authorized(current_job, current_job.config)):
            raise TransportError("connection", "The runtime check expired or its authorization changed.")

    try:
        if wanted == "trellum":
            result = _check_native(config, cfg.org, job.requester, before_step)
        else:
            result = llm.check_workspace_runtime(config, timeout=45.0, org=cfg.org, actor=job.requester, before_step=before_step)
    except Exception:
        result = {"ok": False, "message": f"{LABELS[wanted]} compatibility check could not complete. Check the runtime installation and provider connection."}
    with transaction.atomic():
        cfg = Config.objects.select_for_update().select_related("org").filter(pk=pk).first()
        job = Switch.objects.select_related("requester").filter(config_id=pk, token=token, state=RUNNING[wanted]).first()
        if not cfg or not job:
            return True
        if not still_authorized(job, cfg):
            result = {"ok": False, "message": "The check expired or the saved settings or administrator access changed."}
        elif wanted == "trellum":
            if result.get("ok"):
                stored = cfg.connection_check or {}
                checks = dict(stored.get("checks", {})) if stored.get("revision") == cfg.config_revision else {}
                checks.update(result["checks"])
                cfg.connection_check = {"revision": cfg.config_revision, "checks": checks}
                ready, reason = llm.availability_for_config(cfg, "chat")
                if ready:
                    cfg.workspace_runtime = "trellum"
                    cfg.save(update_fields=["connection_check", "workspace_runtime"])
                else:
                    result = {"ok": False, "message": reason}
        elif result.get("ok") or cfg.effective_workspace_runtime == "opencode":
            proof = {**result, "tested_model": config.model}
            stored = cfg.connection_check or {}
            checks = dict(stored.get("checks", {})) if stored.get("revision") == cfg.config_revision else {}
            checks["opencode_chat"] = proof
            cfg.connection_check = {"revision": cfg.config_revision, "checks": checks}
            ready, reason = llm.opencode_ready(llm.LLMConfig.from_config(cfg))
            if ready:
                cfg.workspace_runtime = "opencode"
                cfg.save(update_fields=["connection_check", "workspace_runtime"])
            elif result.get("ok"):
                result = {"ok": False, "message": reason}
            else:
                cfg.save(update_fields=["connection_check"])
        job.state = "done" if result.get("ok") else "failed"
        job.message = (f"Workspace Chat now uses {LABELS[wanted]}." if result.get("ok") else
                       str(result.get("message") or f"{LABELS[wanted]} compatibility check failed.")[:512])
        job.changed_at = timezone.now()
        job.save(update_fields=["state", "message", "changed_at"])
        audit_system("assistant.config.update", org=cfg.org, outcome="success" if result.get("ok") else "failure",
                     workspace_runtime=wanted, runtime_state=job.state, requested_by=job.requester_id)
    return True


def start_for_worker(*, is_runner):
    if not is_runner:
        return None
    from apps.assistant.review_preparation import ReviewThread
    thread = ReviewThread([], name="workspace-runtime-check", tick=process_next, timeout=3)
    thread.start()
    return thread
