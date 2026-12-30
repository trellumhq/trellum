"""Browser entry points for hosted repository onboarding."""
import base64
import hashlib
import secrets
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from apps.core import impersonation, roles
from apps.core.audit import audit
from apps.core.permissions import require_studio_role
from apps.core.request_access import request_org_access

from . import provider_api as api
from .models import Studio, StudioRepo
from .provider_models import RepositoryOnboarding as Flow, StudioRepoProviderCredential as Credential
from .provider_operations import FLOW_TTL, RUNNING, queue


def _digest(kind, value):
    return salted_hmac("repository-onboarding-" + kind, value, algorithm="sha256").hexdigest()


def _browser_allowed(request):
    if (not request.user.is_authenticated or not request.session.session_key
            or getattr(request, "api_key", None) is not None or impersonation.is_impersonating(request)
            or not request.is_secure()):
        raise Http404


def _check_owner(request, flow):
    if (flow.user_id != request.user.pk
            or not constant_time_compare(flow.session_digest, _digest("session", request.session.session_key))
            or not api.config(flow.provider)):
        raise Http404


def _urls(studio):
    return {"org_slug": studio.org.slug, "studio_slug": studio.slug}


def _status(request, flow, error="", status=None):
    if flow.expires_at <= timezone.now():
        flow.status = "expired"
    cfg = api.config(flow.provider)
    selection = flow.result.get("selected", {})
    return render(request, "studios/repo_provider_flow.html", {
        "org": request.org, "studio": request.studio, "flow": flow,
        "provider_label": api.LABELS[flow.provider], "allow_writes": cfg.get("write", False),
        "allow_create": cfg.get("write", False) and not StudioRepo.objects.filter(
            studio=request.studio, last_synced_sha__gt="",
        ).exists(),
        "pending": flow.status in RUNNING, "error": error,
        "manifest_lines": api.manifest_content(selection.get("reports_path", "reports")).splitlines(),
        "installation_url": (f"https://github.com/apps/{cfg['app_slug']}/installations/new"
                             if flow.provider == "github" else ""),
    }, status=status or (202 if flow.status in RUNNING else 200))


def _start(request):
    provider = request.POST.get("provider", "")
    cfg = api.config(provider)
    if not cfg:
        raise Http404
    if StudioRepo.objects.filter(studio=request.studio).exclude(repo_url="").exists():
        messages.error(request, "Disconnect the current repository before connecting a hosted provider.")
        return redirect("studio-repo", **_urls(request.studio))

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48) if provider != "bitbucket" else ""
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    callback_url = settings.TRELLUM_REPO_PROVIDER_ORIGIN.rstrip("/") + reverse("repository-provider-callback")
    now = timezone.now()
    # Serialize starts before a workflow exists as well as later operations.
    Studio.objects.select_for_update().get(pk=request.studio.pk)
    current = Flow.objects.select_for_update().filter(studio=request.studio).first()
    if current and current.status in RUNNING and current.expires_at > now:
        return HttpResponseForbidden("A repository provider operation is already in progress.")
    create_first = request.POST.get("setup_intent") == "create" and cfg.get("write", False)
    Flow.objects.update_or_create(studio=request.studio, defaults={
        "provider": provider, "user": request.user, "session_digest": _digest("session", request.session.session_key),
        "state_digest": _digest("state", state), "pkce_verifier": verifier, "callback_url": callback_url,
        "authorization": "", "status": "authorize", "operation": "",
        "result": {"create_first": True} if create_first else {},
        "expires_at": now + FLOW_TTL, "lease_expires_at": None, "payload": "",
    })
    return redirect(api.authorization_url(provider, callback_url, state, challenge))


def _admit(request, flow, action):
    if flow.status != "ready" or not flow.authorization or flow.expires_at <= timezone.now():
        raise ValidationError("This authorization can’t be used. Start the connection again.")
    if action == "inspect":
        key = api.repository_key(flow.provider, request.POST.get("repository_path", "") or request.POST.get("repository", ""))
        from apps.runner.gitsync import validate_repo_fields

        reports_path = request.POST.get("reports_path", "reports").strip().rstrip("/")
        if (not reports_path or len(reports_path) > 200
                or any(part in ("", ".", "..") for part in reports_path.split("/"))):
            raise ValidationError("Enter a reports directory within the repository.")
        try:
            validate_repo_fields(reports_path, "main")
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        for name in ("selected", "review", "review_branch"):
            flow.result.pop(name, None)
        queue(flow, action, {"key": key, "reports_path": reports_path})
    elif action == "list":
        queue(flow, action, {})
    elif action == "create":
        name = request.POST.get("name", "")
        workspace = request.POST.get("workspace", "")
        if (not api.config(flow.provider).get("write") or flow.result.get("created") or not api.SLUG.fullmatch(name)
                or request.POST.get("confirm_create") != "yes"
                or (flow.provider == "bitbucket" and not api.SLUG.fullmatch(workspace))):
            raise ValidationError("Enter a repository name and confirm private repository creation.")
        queue(flow, action, {"name": name, "workspace": workspace})
    elif action == "propose":
        info = flow.result.get("selected", {})
        if (not api.config(flow.provider).get("write") or not info.get("write") or not info.get("head")
                or info.get("existing") or flow.result.get("review_branch")
                or request.POST.get("base_head") != info["head"]
                or request.POST.get("repository") != info["key"]
                or request.POST.get("reports_path") != info["reports_path"]
                or request.POST.get("confirm_proposal") != "yes"):
            raise ValidationError("Inspect the repository and confirm the proposed file before sending it for review.")
        queue(flow, action, {})
    else:
        raise Http404


def _connect(request, flow):
    from .repository_connection import connect_repository

    info = flow.result.get("selected", {})
    if not flow.authorization or flow.status != "ready" or flow.expires_at <= timezone.now() or not info.get("head"):
        raise ValidationError("Choose and inspect a repository with a default branch.")
    # Binding the submitted form to the inspected branch prevents stale tabs
    # from connecting the repository selected by a later operation.
    if (request.POST.get("base_head") != info["head"] or request.POST.get("repository") != info["key"]
            or request.POST.get("reports_path") != info["reports_path"]):
        raise ValidationError("The selection changed. Review the current repository before connecting.")
    repo = connect_repository(
        request.studio, repo_url=api.clone_url(flow.provider, info["key"]),
        branch=info["branch"], path=info["reports_path"],
        auth_method="hosted",
    )
    publish_granted = request.POST.get("confirm_publish") == "yes"
    if publish_granted and not (flow.provider == "github" and api.config("github").get("write") and info["write"]):
        raise ValidationError("GitHub publishing authority isn’t available for this repository.")
    Credential.objects.create(
        repo=repo, provider=flow.provider, repository_key=info["key"], installation_id=info["installation"],
        github_repo_id=info["github_repo_id"], publish_granted=publish_granted,
        authorization=flow.authorization if flow.provider != "github" else "",
    )
    audit(request, "studio.repo_update", target=request.studio, repo=repo.repo_url, provider=flow.provider)
    flow.delete()
    messages.success(request, "Repository connected. The worker will check for reports.")
    return redirect("studio-repo", **_urls(request.studio))


@require_studio_role(roles.ADMIN)
@never_cache
@require_http_methods(["GET", "POST"])
def repository_provider(request, org_slug, studio_slug):  # noqa: ARG001
    _browser_allowed(request)
    error = ""
    if request.method == "POST":
        action = request.POST.get("action", "")
        with transaction.atomic():
            if action == "start":
                return _start(request)
            # Same lock order as starts and the common repository connection service.
            Studio.objects.select_for_update().get(pk=request.studio.pk)
            flow = Flow.objects.select_for_update().filter(studio=request.studio).first()
            if flow is None:
                raise Http404
            _check_owner(request, flow)
            try:
                # The savepoint rolls back a partially applied connection.
                with transaction.atomic():
                    if action == "connect":
                        return _connect(request, flow)
                    _admit(request, flow, action)
            except (ValidationError, api.ProviderError) as exc:
                error = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
    else:
        flow = Flow.objects.filter(studio=request.studio).first()
        if flow is None:
            raise Http404
        _check_owner(request, flow)
    return _status(request, flow, error, status=400 if error else None)


@never_cache
@require_GET
def repository_provider_callback(request):
    _browser_allowed(request)
    state = request.GET.get("state", "")
    code = request.GET.get("code", "")
    if not 30 <= len(state) <= 64 or len(code) > 1024:
        raise Http404
    with transaction.atomic():
        flow = Flow.objects.select_for_update().filter(state_digest=_digest("state", state), status="authorize",
                                                       expires_at__gt=timezone.now()).first()
        if flow is None:
            raise Http404
        _check_owner(request, flow)
        studio = flow.studio
        access = request_org_access(request, studio.org)
        if not access.is_member or not roles.at_least(access.role_for(studio), roles.ADMIN):
            raise Http404
        configured = urlsplit(flow.callback_url)
        if request.get_host().lower() != configured.netloc.lower():
            raise Http404
        flow.state_digest = ""
        if request.GET.get("error") or not code:
            flow.status = "failed"
            flow.pkce_verifier = ""
            flow.save(update_fields=["state_digest", "status", "pkce_verifier"])
        else:
            queue(flow, "exchange", {"code": code})
    response = redirect("studio-repository-provider", **_urls(studio))
    response["Referrer-Policy"] = "no-referrer"
    return response
