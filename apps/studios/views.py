"""Studio-scoped settings pages (members for now; repo and data sources
land with their milestones)."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import PurePosixPath

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.template import TemplateDoesNotExist
from django.template.loader import select_template
from django.utils import timezone
from django.views.decorators.http import require_POST, require_http_methods

from apps.core import roles
from apps.core.audit import audit
from apps.core.choice_requests import choice_response, search_page, selected_by_id
from apps.core.form_responses import is_settings_request, settings_error, settings_success
from apps.core.limits import INLINE_LIMIT
from apps.core.permissions import require_studio_role
from apps.core.report_access import selected_report_access_block_reason
from apps.orgs.models import OrgMembership

from .forms import DefaultAudiencesForm, StudioRepoForm
from .member_roles import describe_role, inherited_members, member_role_summaries
from .models import RepoPublish, Studio, StudioMembership, StudioRepo
from .repository_connection import disconnect_repository, lock_configuration, save_connection
from .repository_readiness import repo_is_ready


def settings_home(request, org_slug, studio_slug):  # noqa: ARG001
    """/s/<org>/<studio>/settings/ — the studio settings hub is its first tab.

    A pure URL alias: the target enforces the admin requirement.
    """
    return redirect(f"/s/{org_slug}/{studio_slug}/settings/repo")


#: Invisible upper bound on the rows of the studio members screen and on the
#: people listed in its "Add a member" picker. Past it the table shows a note
#: and the picker searches on the server as you type.
MEMBER_LIST_CAP = INLINE_LIMIT


@require_studio_role(roles.ADMIN)
def members(request, org_slug, studio_slug):  # noqa: ARG001
    rows = list(
        StudioMembership.objects.filter(studio=request.studio)
        .select_related("user")
        .order_by("user__email")[: MEMBER_LIST_CAP + 1]
    )
    rows_truncated = len(rows) > MEMBER_LIST_CAP
    rows = rows[:MEMBER_LIST_CAP]
    summaries = {m.user_id: m for m in member_role_summaries(request.studio).filter(
        user_id__in=[row.user_id for row in rows]
    )}
    for row in rows:
        member = summaries.get(row.user_id)
        if member:
            for key, value in describe_role(member, request.studio, row.role).items():
                setattr(row, key, value)
    inherited_page = Paginator(inherited_members(request.studio), 25).get_page(request.GET.get("page"))
    for member in inherited_page:
        for key, value in describe_role(member, request.studio).items():
            setattr(member, key, value)
    org_users = list(_eligible_member_choices(request)[: MEMBER_LIST_CAP + 1])
    choices_truncated = len(org_users) > MEMBER_LIST_CAP
    return render(
        request,
        "studios/members.html",
        {
            "org": request.org,
            "studio": request.studio,
            "rows": rows[:MEMBER_LIST_CAP],
            "rows_truncated": rows_truncated,
            "inherited_page": inherited_page,
            "org_users": org_users[:MEMBER_LIST_CAP],
            "choices_truncated": choices_truncated,
            "member_list_cap": MEMBER_LIST_CAP,
            "studio_role_choices": roles.STUDIO_ROLE_CHOICES,
        },
    )


def _eligible_member_choices(request):
    return OrgMembership.objects.filter(org=request.org).exclude(
        user__studio_memberships__studio=request.studio).select_related("user").order_by("user__email")


@require_studio_role(roles.ADMIN)
@require_http_methods(["GET"])
def api_member_choices(request, org_slug, studio_slug):  # noqa: ARG001
    eligible = _eligible_member_choices(request)
    page = search_page(eligible, (request.GET.get("q") or "").strip(),
                       fields=("user__email", "user__name"), page=request.GET.get("page"))

    def item(member):
        return {"value": str(member.user_id), "label": member.user.email, "hint": ""}
    return choice_response(
        page, item, selected=selected_by_id(eligible, request.GET.get("selected"), field="user_id"),
        pagination={"page": page.number, "pages": page.paginator.num_pages,
                    "total": page.paginator.count, "has_next": page.has_next(),
                    "has_previous": page.has_previous()})


@require_studio_role(roles.ADMIN)
def repo_settings(request, org_slug, studio_slug):  # noqa: ARG001
    repo = StudioRepo.objects.filter(studio=request.studio).first()
    audience_form = DefaultAudiencesForm(instance=request.studio)
    if request.method == "POST" and "set_default_audiences" in request.POST:
        fields = DefaultAudiencesForm.Meta.fields
        with transaction.atomic():
            studio = Studio.objects.select_for_update().get(pk=request.studio.pk)
            prior = {field: getattr(studio, field) for field in fields}
            audience_form = DefaultAudiencesForm(request.POST, instance=studio)
            if audience_form.is_valid():
                new = {field: audience_form.cleaned_data[field] for field in fields}
                audience_form.save(commit=False).save(update_fields=fields)
                audit(
                    request, "studio.default_audiences_set", target=request.studio,
                    prior=prior, new=new,
                )
                if is_settings_request(request):
                    return settings_success(request, "Default audiences saved for new reports and analyses.", values=new)
                messages.success(request, "Default audiences saved for new reports and analyses.")
                return redirect(request.path + "#default-audiences")
        if is_settings_request(request):
            return settings_error(request, form=audience_form)
    if request.method == "POST" and "sync_now" in request.POST:
        # The "Sync now" button: flag the repo and let the worker's git thread
        # pull. Enhanced requests stay on the settings page; native forms redirect.
        if repo and repo.repo_url and StudioRepo.objects.filter(
            pk=repo.pk, configuration_generation=repo.configuration_generation,
        ).update(sync_requested=True, sync_reason="manual"):
            audit(request, "git.sync_now", target=request.studio)
            if is_settings_request(request):
                return settings_success(request, "Sync scheduled — the worker pulls within seconds.", sync_requested=True)
            messages.success(request, "Sync scheduled — the worker pulls within seconds.")
        else:
            if is_settings_request(request):
                return settings_error(request, "Configure a repository first.")
            messages.error(request, "Configure a repository first.")
        return redirect(request.path)
    if request.method == "POST" and "set_mode" in request.POST:
        # The segmented Publishing control: one field, same rules as the form.
        mode = request.POST.get("publish_mode")
        if not (repo and repo.repo_url) or mode not in dict(StudioRepo.PUBLISH_CHOICES):
            if is_settings_request(request):
                return settings_error(request, "Configure a repository first.", errors={"publish_mode": ["Configure a repository first."]})
            messages.error(request, "Configure a repository first.")
            return redirect(request.path)
        with transaction.atomic():
            generation = repo.configuration_generation
            repo = StudioRepo.objects.select_for_update().get(pk=repo.pk)
            if repo.configuration_generation != generation:
                if is_settings_request(request):
                    return settings_error(request, "The repository connection changed. Open Repository settings again.", status=409)
                messages.error(request, "The repository connection changed. Open Repository settings again.")
                return redirect(request.path)
            if repo.publish_mode == "manual" and mode == "auto":
                # Whatever was held back publishes on the next tick.
                repo.publish_requested = True
                repo.publish_requested_by = request.user
                repo.publish_requested_to = ""
                repo.sync_requested = True
                repo.sync_reason = "manual"
            repo.publish_mode = mode
            repo.save(update_fields=[
                "publish_mode", "publish_requested", "publish_requested_by",
                "publish_requested_to", "sync_requested", "sync_reason", "updated_at",
            ])
        audit(
            request, "studio.repo_update", target=request.studio,
            repo=repo.repo_url, publish_mode=mode,
        )
        if is_settings_request(request):
            return settings_success(request, "Publishing mode saved.", publish_mode=mode, repo_configured=True)
        messages.success(
            request,
            "Every push now goes live." if mode == "auto"
            else "Pushes now wait for you to publish them.",
        )
        return redirect(request.path)
    if request.method == "POST" and "set_default_audiences" not in request.POST:
        form = None
        try:
            with transaction.atomic():
                lock_configuration(request.studio)
                repo = StudioRepo.objects.filter(studio=request.studio).first()
                if "disconnect_repository" in request.POST:
                    if not repo or str(repo.configuration_generation) != request.POST.get("configuration_generation"):
                        raise ValidationError("The connection changed. Open Repository settings again and confirm the current connection.")
                    disconnect_repository(repo)
                    audit(request, "studio.repo_disconnect", target=request.studio)
                    message = "Repository disconnected. Published reports and analyses are still available."
                    if is_settings_request(request):
                        return settings_success(request, message, repo_configured=False)
                    messages.success(request, message)
                    return redirect(request.path)
                generation = request.POST.get("configuration_generation")
                current = str(repo.configuration_generation) if repo else ""
                if generation is not None and generation != current:
                    raise ValidationError("The connection changed. Open Repository settings again before saving.")
                was_manual = bool(repo and repo.repo_url and repo.publish_mode == "manual")
                form = StudioRepoForm(request.POST, instance=repo)
                if form.is_valid():
                    obj = form.save(commit=False)
                    obj.studio = request.studio
                    if was_manual and obj.publish_mode == "auto":
                        obj.publish_requested = True
                        obj.publish_requested_by = request.user
                    save_connection(obj)
                    audit(request, "studio.repo_update", target=request.studio,
                          repo=obj.repo_url, publish_mode=obj.publish_mode)
                    message = "Repository settings saved. The worker will verify the project."
                    if is_settings_request(request):
                        return settings_success(
                            request, message, repo_configured=True, publish_mode=obj.publish_mode,
                            sync_requested=True, values={"token": "", "webhook_secret": ""},
                        )
                    messages.success(request, message)
                    return redirect(request.path)
                repo = StudioRepo.objects.filter(studio=request.studio).first()
        except ValidationError as exc:
            if form is None:
                if is_settings_request(request):
                    return settings_error(request, exc.messages[0], status=409)
                messages.error(request, exc.messages[0])
                return redirect(request.path)
            form.add_error(None, exc)
            repo = StudioRepo.objects.filter(studio=request.studio).first()
        if is_settings_request(request):
            return settings_error(request, form=form)
    else:
        form = StudioRepoForm(instance=repo)

    try:
        repo_provider_template = select_template(["studios/repo_providers.html"]).template
    except TemplateDoesNotExist:
        repo_provider_template = None
    from apps.core.instance import base_url

    webhook_url = (
        f"{base_url()}/s/{request.org.slug}/{request.studio.slug}/api/git/webhook"
    )
    try:
        history_limit = max(1, min(int(request.GET.get("history", 20)), 200))
    except ValueError:
        history_limit = 20
    history = RepoPublish.objects.filter(studio=request.studio).select_related("published_by")
    publishes = list(history[: history_limit + 1])
    history_more = len(publishes) > history_limit
    publishes = publishes[:history_limit]
    for row in publishes:
        reports = (row.summary or {}).get("reports") or {}
        row.reports_changed = sum(len(v) for v in reports.values())
    pending = (repo.pending_changes or {}) if repo else {}
    from apps.runner.studio_files import check_studio_files

    studio_files = check_studio_files(repo)
    commits = pending.get("commits") or ()
    for commit in commits:
        # git's %aI is a string; the template wants a datetime for timesince.
        try:
            commit["when"] = datetime.fromisoformat(commit.get("date") or "")
        except (TypeError, ValueError, AttributeError):
            pass  # malformed entry: rendered without a relative time
    reports = pending.get("reports") or {}
    # The runner has missed at least two polls: the remote column is stale.
    stale = bool(
        repo and repo.remote_checked_at and repo.sync_interval_minutes
        and repo.remote_checked_at
        < timezone.now() - timedelta(minutes=2 * repo.sync_interval_minutes)
    )
    configured_path = PurePosixPath(repo.path if repo and repo.repo_url else "reports")
    manifest = "schema_version: 1"
    if configured_path.name != "reports":
        manifest += f"\nreports_path: {json.dumps(configured_path.name)}"
    return render(
        request,
        "studios/repo.html",
        {
            "org": request.org,
            "studio": request.studio,
            "form": form,
            "audience_form": audience_form,
            "audience_block_reason": selected_report_access_block_reason(),
            "repo": repo,
            "studio_files": studio_files,
            "repo_ready": repo_is_ready(repo) and studio_files["ready"],
            "repo_provider_template": repo_provider_template,
            "project_subfolder": str(configured_path.parent),
            "project_manifest_path": str(configured_path.parent / "trellum.yaml"),
            "project_manifest_preview": manifest,
            "custom_reports_path": configured_path.name != "reports",

            "webhook_url": webhook_url,
            "pending": pending,
            "ahead": pending.get("commits_total") or len(commits),
            "rebuild_count": len(reports.get("added") or ()) + len(reports.get("modified") or ()),
            "remote_stale": stale,
            "last_publish": history.filter(status="ok").first(),
            "publishes": publishes,
            "history_limit": history_limit,
            "history_more": history_more,
        },
    )


def _theme_redirect(request):
    """Same-site-only ``next``, defaulting back to the studio dashboard --
    mirrors the safety check the retired global
    ``apps.accounts.views.theme_set`` used to do (a leading "//" is
    protocol-relative and would leave the site)."""
    fallback = f"/s/{request.org.slug}/{request.studio.slug}/"
    next_url = request.POST.get("next") or fallback
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = fallback
    return redirect(next_url)


@require_studio_role(roles.VIEWER)
@require_POST
def theme_set(request, org_slug, studio_slug):  # noqa: ARG001
    """Set the calling viewer's personal theme override for THIS studio --
    apps.core.themes.resolve_studio_theme rung 1. Both the studio header's
    Appearance picker and the report page's own in-report picker post here.
    A personal appearance choice, not an administrative act: unlike
    ``theme_set_default`` below, this is not audited (same as the retired
    global ``apps.accounts.views.theme_set``).
    """
    from trellum.themes import THEME_REGISTRY

    if request.org.lock_studio_theme:
        messages.error(request, "Your organization has locked this studio's theme.")
        return _theme_redirect(request)

    theme = (request.POST.get("theme") or "").strip()
    if theme and theme not in THEME_REGISTRY:
        messages.error(request, "That theme is not available.")
        return _theme_redirect(request)

    from apps.studios.models import StudioPreference

    if theme:
        StudioPreference.objects.update_or_create(
            user=request.user, studio=request.studio, defaults={"theme": theme}
        )
    else:
        StudioPreference.objects.filter(user=request.user, studio=request.studio).delete()
    return _theme_redirect(request)


@require_studio_role(roles.ADMIN)
@require_POST
def theme_set_default(request, org_slug, studio_slug):  # noqa: ARG001
    """Studio admin: set this studio's own default theme --
    apps.core.themes.resolve_studio_theme rung 2 (falls back straight to
    the Trellum default when left blank; the org no longer has a palette
    rung of its own to fall back to first, see explicit_studio_theme's
    docstring). The Studio settings -> Appearance page (appearance_settings
    above) posts here; so did the tab bar's admin-only chip before it moved
    off the rail. An administrative act, unlike the personal override
    above: audited.
    """
    from trellum.themes import THEME_REGISTRY

    theme = (request.POST.get("theme") or "").strip()
    if theme and theme not in THEME_REGISTRY:
        if is_settings_request(request):
            return settings_error(request, "That theme is not available.", errors={"theme": ["That theme is not available."]})
        messages.error(request, "That theme is not available.")
        return _theme_redirect(request)

    request.studio.theme = theme
    request.studio.save(update_fields=["theme"])
    audit(
        request, "studio.theme_set", target=request.studio,
        theme=theme or "(default)",
    )
    if is_settings_request(request):
        return settings_success(request, "Studio theme updated.", theme=theme)
    messages.success(request, "Studio theme updated.")
    return _theme_redirect(request)


@require_studio_role(roles.ADMIN)
def appearance_settings(request, org_slug, studio_slug):  # noqa: ARG001
    """Studio settings -> Appearance: the studio admin's own default-palette
    control (apps.core.themes.resolve_studio_theme rung 2), moved off the
    tab bar after live owner testing found it sitting right beside the
    viewer's personal picker as two identical unlabeled dropdowns
    (.lavish/theming-controls-design.html). Same admin gate as every other
    studio-settings page (Repository, Data sources, Members).

    A pure GET render -- the form on this page posts straight to
    ``theme_set_default`` above (same POST endpoint the old tab-bar chip
    used), just with ``next`` pointed back at this page instead of the
    dashboard, so saving reloads the settings page rather than bouncing the
    admin out of settings.
    """
    from trellum.themes import DEFAULT_THEME_NAME

    return render(
        request,
        "studios/appearance.html",
        {
            "org": request.org,
            "studio": request.studio,
            "default_theme_name": DEFAULT_THEME_NAME,
        },
    )


@require_studio_role(roles.ADMIN)
@require_POST
def member_set(request, org_slug, studio_slug):  # noqa: ARG001
    value = request.POST.get("user_id", "")
    if not value.isdecimal() or len(value) > 19 or int(value) > 9223372036854775807:
        raise Http404
    m = OrgMembership.objects.filter(
        org=request.org, user_id=value
    ).first()
    if m is None:
        raise Http404
    role = request.POST.get("role", "")
    if role == "":
        StudioMembership.objects.filter(user=m.user, studio=request.studio).delete()
        audit(request, "studio.member_remove", target=m.user, studio=request.studio.slug)
    elif role in dict(roles.STUDIO_ROLE_CHOICES):
        StudioMembership.objects.update_or_create(
            user=m.user, studio=request.studio, defaults={"role": role}
        )
        audit(
            request,
            "studio.member_set",
            target=m.user,
            studio=request.studio.slug,
            role=role,
        )
    else:
        if is_settings_request(request):
            return settings_error(request, "Invalid role.", errors={"role": ["Invalid role."]})
        messages.error(request, "Invalid role.")
    if is_settings_request(request):
        return settings_success(request, "Studio member role saved.", refresh=[f"member-role-{m.user_id}"])
    return redirect(f"/s/{request.org.slug}/{request.studio.slug}/settings/members")
