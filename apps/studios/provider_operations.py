"""Single-use, leased provider operations scoped to one studio and account."""
import json
import logging
import posixpath
import secrets
import time
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.core import roles
from apps.core.request_access import actor_studio_access

from . import provider_api as api
from .provider_models import RepositoryOnboarding as Flow

logger = logging.getLogger(__name__)
FLOW_TTL = timedelta(minutes=20)
LEASE = timedelta(minutes=6)
RUNNING = ("queued", "running")
_next_expiration = 0.0


def queue(flow, operation, payload):
    """The caller holds the workflow row lock."""
    flow.status = "queued"
    flow.operation = operation
    flow.payload = json.dumps(payload)
    flow.expires_at = timezone.now() + FLOW_TTL
    flow.save()


def expire(now):
    Flow.objects.filter(status__in=("authorize", "ready", "queued"), expires_at__lte=now).update(
        status="expired", payload="", authorization="", pkce_verifier="", state_digest="",
    )
    Flow.objects.filter(status="running", lease_expires_at__lte=now).update(
        status="unconfirmed", payload="", authorization="", pkce_verifier="", state_digest="",
    )
    Flow.objects.filter(expires_at__lte=now - FLOW_TTL).exclude(status="running").delete()


def execute(flow):
    provider = flow.provider
    operation = flow.operation
    payload = json.loads(flow.payload)
    result = dict(flow.result)
    authorization = json.loads(flow.authorization) if flow.authorization else {}
    if operation == "exchange":
        form = {
            "grant_type": "authorization_code", "code": payload["code"], "redirect_uri": flow.callback_url,
        }
        if flow.pkce_verifier:
            form["code_verifier"] = flow.pkce_verifier
        authorization = api.exchange(provider, **form)
        # Store a successful exchange even if discovery fails, so a one-use
        # authorization code never has to be replayed.
        Flow.objects.filter(pk=flow.pk, status="running", lease_expires_at=flow.lease_expires_at).update(
            authorization=json.dumps(authorization), payload="", pkce_verifier="",
        )
    elif authorization.get("expires") and authorization["expires"] <= time.time() + 90:
        authorization = api.refresh(provider, authorization)
        Flow.objects.filter(pk=flow.pk, status="running", lease_expires_at=flow.lease_expires_at).update(
            authorization=json.dumps(authorization),
        )
    token = authorization["token"]
    if operation in ("exchange", "list"):
        result["choices"] = api.list_repos(provider, token)
    elif operation == "inspect":
        info = api.repo_info(provider, payload["key"], token)
        from apps.runner.gitsync import validate_repo_fields

        if info["branch"]:
            try:
                validate_repo_fields(payload["reports_path"], info["branch"])
            except ValueError as exc:
                raise api.ProviderError("The provider returned an unsupported branch or reports directory.") from exc
        info["reports_path"] = payload["reports_path"]
        info["manifest"] = posixpath.join(posixpath.dirname(info["reports_path"]), "trellum.yaml")
        result["selected"] = info
        result.pop("review", None)
        if info["branch"]:
            head = api.base_head(provider, token, info)
            info["head"] = head
            info["existing"] = api.manifest_exists(provider, token, info["key"], head, info["manifest"])
    elif operation == "create":
        result["created"] = api.create_private(provider, payload["name"], payload["workspace"], token)
    elif operation == "propose":
        info = result["selected"]
        current = api.repo_info(provider, info["key"], token)
        if (not api.config(provider).get("write") or not current["write"]
                or info["branch"] != current["branch"] or info["installation"] != current["installation"]
                or info["github_repo_id"] != current["github_repo_id"]):
            raise api.ProviderError("Repository write authority or the default branch changed. Choose the repository again.")
        head = api.base_head(provider, token, info)
        if head != info["head"] or api.manifest_exists(provider, token, info["key"], head, info["manifest"]):
            raise api.ProviderError("The repository changed since inspection. Choose the repository again.")
        branch = "trellum-setup-" + secrets.token_hex(8)
        # Keep the review branch name visible if a later request fails.
        result["review_branch"] = branch
        Flow.objects.filter(pk=flow.pk, status="running", lease_expires_at=flow.lease_expires_at).update(result=result)
        result["review"] = api.propose_manifest(provider, token, info, head, branch)
    return result, authorization


def run_once(pools):
    global _next_expiration
    now = timezone.now()
    if time.monotonic() >= _next_expiration:
        expire(now)
        _next_expiration = time.monotonic() + 30
    waiting = Flow.objects.filter(status="queued", expires_at__gt=now)
    if pools:
        waiting = waiting.filter(studio__pool__in=pools)
    with transaction.atomic():
        flow = waiting.select_for_update(skip_locked=True).order_by("expires_at", "pk").first()
        if flow is None:
            return False
        flow.status = "running"
        flow.lease_expires_at = now + LEASE
        flow.save(update_fields=["status", "lease_expires_at"])

    scoped = Flow.objects.filter(pk=flow.pk, status="running", lease_expires_at=flow.lease_expires_at)
    try:
        access = actor_studio_access(flow.user, flow.studio)
        if not roles.at_least(access.role, roles.ADMIN) or not api.config(flow.provider):
            raise api.ProviderError("This studio's provider setup is no longer authorized.")
        result, authorization = execute(flow)
    except api.ProviderError as exc:
        # Keep only verified data, and never retry a possibly completed write.
        saved = scoped.first()
        if saved is not None:
            uncertain = (flow.operation in ("propose", "create")
                         and (isinstance(exc, api.ProviderUnavailable) or "review_branch" in saved.result))
            status = "unconfirmed" if uncertain else "ready" if saved.authorization else "failed"
            scoped.update(
                result={**saved.result, "error": str(exc)}, status=status, payload="", pkce_verifier="",
                **({"authorization": ""} if uncertain else {}),
            )
    except Exception as exc:  # noqa: BLE001 - response shapes and local faults cannot leak credentials
        logger.warning("Provider workflow %s failed (%s)", flow.pk, type(exc).__name__)
        scoped.update(status="unconfirmed", authorization="", payload="", pkce_verifier="")
    else:
        result.pop("error", None)
        scoped.update(result=result, authorization=json.dumps(authorization), status="ready", payload="", pkce_verifier="")
    return True
