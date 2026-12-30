"""What the assistant may change on the portal, and how an approved proposal runs.

The catalogue (:data:`apps.assistant.tools.TOOL_SCHEMAS`) says which tools
mutate and which role they need. This module turns a mutating call into a
proposal -- summary, the secret fields the card must collect, the role the
approver needs -- and, once approved, runs it through the same code path the
portal's own forms and endpoints use. Nothing here runs during a turn. The
MCP door (:mod:`apps.assistant.mcp`) calls the same :func:`execute` without
a proposal: the caller's harness asked them, and the audit row says ``via=mcp``.

Rationale and the catalogue's shape: internal documentation
``internal design notes`` §2-§3 (ticket #145).
"""
from __future__ import annotations

from apps.core import roles

#: One rung above the studio roles: viewer < developer < admin < org_admin.
ORG_ADMIN = "org_admin"
_RANK = {roles.VIEWER: 1, roles.DEVELOPER: 2, roles.ADMIN: 3, ORG_ADMIN: 4}


def rank(role: str | None) -> int:
    return _RANK.get(role or "", 0)


class ActionFailed(Exception):
    """The action ran and did not achieve what was asked (a connection test
    that failed). The message is the result the card shows."""


def _binding(studio, name: str):
    """The credentials a build of ``studio`` would use for ``name``: the
    studio's own row, else the organization's shared one."""
    from apps.datasources.models import DataSource

    return (
        DataSource.objects.filter(studio=studio, name=name).first()
        or DataSource.objects.filter(org=studio.org, name=name).first()
    )


def _source_target(studio, name, *, org_level=False, effective_only=False):
    from dataclasses import replace
    from apps.datasources.catalog import states_for
    from apps.datasources.models import DataSource
    from apps.datasources.testing import draft_revision

    state = states_for(studio, [name])[name]
    effective_revision = draft_revision(state)
    target = state.binding if effective_only else (
        DataSource.objects.filter(org_id=studio.org_id, name=name).first() if org_level else
        DataSource.objects.filter(studio=studio, name=name).first()
    )
    return {
        "org_id": studio.org_id, "studio_id": studio.pk,
        "scope": "effective" if effective_only else "org" if org_level else "studio",
        "binding_id": target.pk if target else None,
        "declaration_id": state.declaration.pk if state.declaration else None,
        "revision": draft_revision(replace(state, binding=target)),
        "effective_revision": effective_revision,
    }


def _validate_source_target(studio, tool, args, *, proposal=False):
    target = args.get("target")
    if target is None and not proposal:
        return
    current = _source_target(studio, args["name"], org_level=bool(args.get("org_level")),
                             effective_only=tool == "test_data_source")
    if target != current:
        raise ActionFailed("The source owner, binding or repository declaration changed. Review a new proposal.")


def _repo(studio):
    repo = getattr(studio, "repo", None)
    return repo if repo is not None and repo.repo_url else None


# ── Alerts ──────────────────────────────────────────────────────────────────

#: What a create_alert call means when the model leaves a field out: the
#: card shows the rule exactly as it will be saved.
_ALERT_DEFAULTS = {
    "instructions": "", "trigger": "after_build", "recipient_roles": [],
    "recipient_emails": [], "cooldown_hours": 24, "notification_policy": "repeat",
}
_ALERT_INTS = ("send_hour", "send_minute", "weekday", "month_day", "cooldown_hours")
#: The fields ``AlertRule.clean`` validates (the delivery schedule's own).
_ALERT_CLEANED = ("freq", "send_hour", "send_minute", "weekday", "month_day", "timezone", "recipient_roles")


def _alert_fields(studio, args: dict, rule=None):
    """Validate the alert fields present in ``args`` the way the Alerts form
    would. Returns ``(fields, users)`` -- the plain values a proposal stores
    and the resolved individual recipients -- or an ``"Error: …"`` string.
    With ``rule`` (an update) only the given keys are checked, against the
    rule's current values."""
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    from apps.alerts.models import AlertRule
    from apps.reports.models import Report
    from apps.reports.notify import intersect_with_studio

    fields: dict = {}
    users: list = []
    if "name" in args:
        fields["name"] = str(args.get("name") or "").strip()[:200]
        if not fields["name"]:
            return "Error: 'name' is required."
    if "report" in args:
        slug = str(args.get("report") or "").strip()
        if not Report.objects.filter(studio=studio, slug=slug, present_in_scan=True, kind=Report.KIND_REPORT).exists():
            return f"Error: no report '{slug}' in this studio (check the slug with list_reports)."
        fields["report"] = slug
    if "instructions" in args:
        fields["instructions"] = str(args.get("instructions") or "").strip()
    if "trigger" in args:
        fields["trigger"] = str(args.get("trigger") or AlertRule.TRIGGER_AFTER_BUILD)
        if fields["trigger"] not in dict(AlertRule.TRIGGER_CHOICES):
            return f"Error: trigger must be 'after_build' or 'schedule', not '{fields['trigger']}'."
    if "freq" in args:
        fields["freq"] = str(args.get("freq") or AlertRule.FREQ_DAILY)
        if fields["freq"] not in dict(AlertRule.FREQ_CHOICES):
            return f"Error: unknown freq '{fields['freq']}'."
    if "timezone" in args:
        fields["timezone"] = str(args.get("timezone") or "UTC")
    if "notification_policy" in args:
        fields["notification_policy"] = str(args.get("notification_policy") or "repeat")
        if fields["notification_policy"] not in dict(AlertRule.POLICY_CHOICES):
            return "Error: notification_policy must be 'repeat' or 'transition'."
    for key in _ALERT_INTS:
        if key in args:
            try:
                fields[key] = int(args[key])
            except (TypeError, ValueError):
                return f"Error: '{key}' must be a whole number."
    if "recipient_roles" in args:
        got = args.get("recipient_roles") or []
        fields["recipient_roles"] = [str(r) for r in (got if isinstance(got, list) else [got])]
    if "recipient_emails" in args:
        got = args.get("recipient_emails") or []
        emails = [str(e).strip() for e in (got if isinstance(got, list) else [got]) if str(e).strip()]
        found = get_user_model().objects.filter(email__in=emails, is_active=True)
        users = intersect_with_studio(found, studio)
        known = {u.email.lower() for u in users}
        unknown = [e for e in emails if e.lower() not in known]
        if unknown:
            return (
                f"Error: not members of this studio: {', '.join(unknown)}. "
                "Recipients must already have access to the studio; ask an admin to add them first."
            )
        fields["recipient_emails"] = sorted(u.email for u in users)
    # The rule as it will be saved, through the same clean() the form runs.
    probe = AlertRule() if rule is None else AlertRule(**{k: getattr(rule, k) for k in _ALERT_CLEANED})
    for key in _ALERT_CLEANED:
        if key in fields:
            setattr(probe, key, fields[key])
    try:
        probe.clean()
    except ValidationError as e:
        return "Error: " + "; ".join(f"{k}: {' '.join(v)}" for k, v in e.message_dict.items())
    if "recipient_roles" in fields:
        fields["recipient_roles"] = probe.recipient_roles  # canonical order
    return fields, users


def _alert_summary(fields: dict, report_name: str) -> str:
    when = "after every build" if fields["trigger"] == "after_build" else "on a schedule"
    to = ", ".join(fields["recipient_roles"] + fields["recipient_emails"]) or "nobody yet"
    return (
        f"Create alert “{fields['name']}” on “{report_name}”, evaluated {when}; "
        f"recipients: {to}; cooldown {fields['cooldown_hours']} h; policy {fields['notification_policy']}"
    )[:300]


def describe(studio, name: str, args: dict, *, actor=None) -> dict | str:
    """What approving this call would do, or an ``"Error: …"`` string.

    Returns ``{"summary", "arguments", "secret_fields", "required_role"}``.
    ``arguments`` is the cleaned, secret-free copy the proposal stores.
    """
    if name == "configure_data_source":
        from apps.datasources.models import RepoDataSource
        from apps.datasources.views import credential_fields

        src = str(args.get("name") or "").strip()
        decl = RepoDataSource.objects.filter(studio=studio, name=src, present=True).first()
        if decl is None:
            return f"Error: no data source named '{src}' is declared in this studio's repository."
        secrets = credential_fields(decl)
        if not secrets:
            return f"Error: data source '{src}' ({decl.type}) takes no credentials."
        org_level = bool(args.get("org_level"))
        return {
            "summary": (
                f"Configure data source “{src}” ({decl.type}) with new credentials, "
                f"shared by every studio in the organization" if org_level else
                f"Configure data source “{src}” ({decl.type}) with new credentials for this studio"
            ),
            "arguments": {"name": src, "org_level": org_level, "target": _source_target(studio, src, org_level=org_level)},
            "secret_fields": secrets,
            "required_role": ORG_ADMIN if org_level else roles.ADMIN,
        }
    if name == "test_data_source":
        src = str(args.get("name") or "").strip()
        if _binding(studio, src) is None:
            return (
                f"Error: no credentials are bound for data source '{src}' -- "
                "propose configure_data_source first."
            )
        return {
            "summary": f"Test the connection of data source “{src}”",
            "arguments": {"name": src, "target": _source_target(studio, src, effective_only=True)},
            "secret_fields": [],
            "required_role": roles.DEVELOPER,
        }
    if name == "run_report":
        from apps.reports.models import Report

        slug = str(args.get("slug") or "").strip()
        report = Report.objects.filter(
            studio=studio, slug=slug, present_in_scan=True,
        ).first()
        if report is None:
            return f"Error: no report '{slug}' in this studio (check the slug with list_reports)."
        return {
            "summary": f"Build report “{report.name or slug}” now",
            "arguments": {"slug": slug},
            "secret_fields": [],
            "required_role": roles.DEVELOPER,
        }
    if name == "publish_repo_changes":
        from apps.studios.repository_readiness import repo_is_ready

        repo = _repo(studio)
        if repo is None:
            return "Error: this studio is not connected to a git repository."
        if not repo_is_ready(repo):
            return "Verify the Trellum project in Studio settings → Repository before publishing through Chat."
        to = str(args.get("to") or "").strip()[:64]
        rebuild = args.get("rebuild")
        summary = "Publish the pending repository changes"
        if to:
            summary += f" reviewed at {to[:8]}"
        if rebuild is not None:
            summary += " and rebuild the changed reports" if rebuild else " without rebuilding"
        arguments = {"to": to} if to else {}
        if rebuild is not None:
            arguments["rebuild"] = bool(rebuild)
        return {
            "summary": summary,
            "arguments": arguments,
            "secret_fields": [],
            "required_role": roles.DEVELOPER,
        }
    if name == "create_alert":
        from apps.reports.models import Report

        spec = _alert_fields(studio, {**_ALERT_DEFAULTS, "name": None, "report": None, **args})
        if isinstance(spec, str):
            return spec
        fields, _ = spec
        report = Report.objects.get(studio=studio, slug=fields["report"])
        return {
            "summary": _alert_summary(fields, report.name or report.slug),
            "arguments": fields,
            "secret_fields": [],
            "required_role": roles.DEVELOPER,
        }
    if name == "update_alert":
        from apps.assistant.alert_access import alert_id, edit_revision, visible_alerts

        rule = visible_alerts(studio, actor).filter(pk=alert_id(args.get("alert_id")) or 0).first()
        if rule is None:
            return "Error: alert rule not found."
        revision = edit_revision(rule)
        if args.get("edit_revision") != revision:
            return "Error: alert settings changed or edit_revision is missing. Use get_alert and propose again."
        spec = _alert_fields(studio, {k: v for k, v in args.items() if k != "alert_id"}, rule)
        if isinstance(spec, str):
            return spec
        fields, _ = spec
        if not fields:
            return "Error: nothing to change -- pass at least one field."
        return {
            "summary": f"Update alert “{rule.name}”: {', '.join(k.replace('_', ' ') for k in fields)}"[:300],
            "arguments": {"alert_id": rule.pk, "edit_revision": revision, **fields},
            "secret_fields": [],
            "required_role": roles.DEVELOPER,
        }
    return f"Error: unknown action '{name}'."


def _save_alert(request, rule, fields: dict, users: list, action: str, meta: dict) -> str:
    """Apply validated ``fields`` to ``rule`` (new or existing), save, set
    the picked recipients, audit; the one line the model relays."""
    from apps.core.audit import audit
    from apps.reports.models import Report

    if "report" in fields:
        rule.report = Report.objects.get(studio=rule.studio, slug=fields["report"])
    for key, value in fields.items():
        if key not in ("report", "recipient_emails"):
            setattr(rule, key, value)
    rule.clean()
    if rule.pk:
        rule.save(update_fields=[key for key in fields if key != "recipient_emails"])
    else:
        rule.save()
    if "recipient_emails" in fields:
        rule.recipients.set(users)
    audit(request, action, target=rule, rule_id=rule.pk, name=rule.name, changed=sorted(fields), **meta)
    verb = "created" if action == "alert.create" else "updated"
    from apps.assistant.alert_access import detail_url, edit_revision

    return (f"Alert “{rule.name}” {verb}; alert_id: {rule.pk}; detail: {detail_url(rule)}; "
            f"edit_revision: {edit_revision(rule)}; condition_revision: {rule.revision}")


def _authorize_action(request, tool: str, args: dict) -> None:
    """Recheck the actor and policy at execution, without request role caches."""
    from django.contrib.auth import get_user_model

    from apps.assistant.tools import TOOL_SCHEMAS
    from apps.core.request_access import actor_studio_access
    from apps.orgs.models import Organization, OrgAssistantConfig

    schema = next((s for s in TOOL_SCHEMAS if s["name"] == tool and s["mutates"]), None)
    if schema is None:
        raise ActionFailed(f"Unknown action '{tool}'.")
    studio = request.studio
    actor = get_user_model().objects.filter(pk=request.user.pk, is_active=True).first()
    org = Organization.objects.filter(pk=studio.org_id, is_active=True).first()
    if actor is None or org is None:
        raise ActionFailed("You can no longer perform this action in this studio.")
    facts = actor_studio_access(actor, studio, org=org)
    role = ORG_ADMIN if facts.is_org_admin else facts.role
    required_role = ORG_ADMIN if tool == "configure_data_source" and args.get("org_level") else schema["role"]
    if rank(role) < rank(required_role):
        raise ActionFailed("You can no longer perform this action in this studio.")
    if not OrgAssistantConfig.objects.filter(org=org, actions_enabled=True).exists():
        raise ActionFailed("Organization assistant actions are disabled.")
    api_key = getattr(request, "api_key", None)
    if api_key is not None:
        from apps.accounts.models import ApiKey

        key = ApiKey.objects.filter(pk=api_key.pk, org=org, user=actor).first()
        if not org.api_keys_enabled or key is None or not key.is_active or not key.can_write:
            raise ActionFailed("A current write API key is required.")


def execute(request, tool: str, args: dict, secrets: dict, *, receipt_protocol=False, **meta) -> str:
    """Run ``tool`` with the cleaned ``args`` :func:`describe` produced, as
    ``request.user`` (rechecking current authorization here), and return the
    sentence to relay. Raises :class:`ActionFailed` when the action ran but
    did not succeed.

    ``secrets`` are the card's values for the ``secret_fields``; they go
    straight to the encrypted column and are stored nowhere else. ``meta``
    lands on the audit row: the panel passes ``proposal_id``, MCP ``via``.
    """
    from apps.core.audit import audit

    if meta.get('proposal_id') is not None:
        from .models import ProposedAction
        from .views import _session_rows
        # The execution service fences purpose again, even if an adapter is
        # bypassed or its request/session object became stale.
        proposal_row = ProposedAction.objects.filter(pk=meta['proposal_id'], tool=tool,
                user=request.user, org=request.org, studio=request.studio,
                arguments=args, session__purpose='portal',
                session__in=_session_rows(request)).first()
        if proposal_row is None:
            raise ActionFailed('This action is unavailable in the current conversation purpose.')
        if receipt_protocol and tool == 'configure_data_source' and proposal_row.result.startswith('Credentials saved'):
            return proposal_row.result
    _authorize_action(request, tool, args)
    studio = request.studio
    if tool == "configure_data_source":
        from django.core.exceptions import PermissionDenied, ValidationError
        from apps.datasources.models import RepoDataSource
        from apps.datasources.source_mutations import source_binding_mutation
        from apps.datasources.views import persist_credentials, binding_state, run_state_check

        try:
            with source_binding_mutation(org_id=studio.org_id, name=args["name"]):
                _authorize_action(request, tool, args)
                _validate_source_target(studio, tool, args, proposal=meta.get("proposal_id") is not None)
                decl = RepoDataSource.objects.filter(studio=studio, name=args["name"], present=True).first()
                if decl is None:
                    raise ActionFailed("The source is no longer declared.")
                if receipt_protocol:
                    from .work import lock_scope
                    from .models import ProposedAction, AssistantSession
                    lock_scope()
                    proposal = ProposedAction.objects.select_for_update().get(pk=meta['proposal_id'], status='approved')
                    if proposal.result:
                        return proposal.result
                    AssistantSession.objects.select_for_update().get(pk=proposal.session_id)
                ds = persist_credentials(request, decl, secrets,
                    org_level=bool(args.get('org_level')), **meta)
                if receipt_protocol:
                    proposal.result = 'Credentials saved. Connection check outcome pending.'
                    proposal.save(update_fields=['result'])
        except (ValidationError, PermissionDenied) as exc:
            raise ActionFailed("Credentials were not saved: " + (" ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc))) from exc
        # The receipt is durable before authority is checked again for external IO.
        try:
            _authorize_action(request, tool, args)
        except ActionFailed as exc:
            raise ActionFailed('Credentials saved; connection test is no longer authorized.') from exc
        ds._check_studio = None if ds.org_id else studio
        ds._admit_unblock = True
        ok, _ = run_state_check(binding_state(ds, ds._check_studio))
        try:
            _authorize_action(request, tool, args)
        except ActionFailed as exc:
            raise ActionFailed('Credentials saved; connection test outcome is no longer authorized.') from exc
        if not ok:
            raise ActionFailed('Credentials saved; connection test failed. See the data source management page.')
        return f'“{decl.name}” connected.'
    if tool == "test_data_source":
        from apps.datasources.testing import check_binding

        from apps.datasources.source_mutations import source_binding_mutation
        with source_binding_mutation(org_id=studio.org_id, name=args["name"]):
            _authorize_action(request, tool, args)
            _validate_source_target(studio, tool, args, proposal=meta.get("proposal_id") is not None)
            ds = _binding(studio, args["name"])
        if ds is None:
            raise ActionFailed(f"No credentials are bound for '{args['name']}'.")
        ok, detail = check_binding(ds, studio)
        _authorize_action(request, tool, args)
        audit(request, "datasource.test", target=ds, name=ds.name, ok=ok, **meta)
        if receipt_protocol:
            if not ok:
                raise ActionFailed('Connection test failed. See the data source management page.')
            return 'Connection OK.'
        if not ok:
            raise ActionFailed(f"Connection test failed: {detail}")
        return f"Connection OK: {detail}" if detail else "Connection OK."
    if tool == "run_report":
        from apps.reports.models import Report
        from apps.runner.services import enqueue

        report = Report.objects.filter(
            studio=studio, slug=args["slug"], present_in_scan=True,
        ).first()
        if report is None:
            raise ActionFailed(f"Report '{args['slug']}' no longer exists.")
        status = enqueue(report, trigger="manual", user=request.user)
        audit(request, "run.enqueue", target=report, slug=report.slug, **meta)
        if status == "queued":
            return f"Build of “{report.name or report.slug}” queued."
        return f"A build of “{report.name or report.slug}” is already running."
    if tool == "publish_repo_changes":
        from apps.reports.views import request_publish
        from apps.studios.repository_readiness import repo_is_ready

        repo = _repo(studio)
        if repo is None:
            raise ActionFailed("This studio is not connected to a git repository.")
        if not repo_is_ready(repo):
            raise ActionFailed("Verify the Trellum project in Studio settings → Repository before publishing through Chat.")
        if not request_publish(request, repo, rebuild=args.get("rebuild"), to=args.get("to"), **meta):
            raise ActionFailed("The repository connection changed. Review the current repository before publishing.")
        return "Publish scheduled -- the worker publishes within seconds."
    if tool in ("create_alert", "update_alert"):
        from django.db import transaction

        from apps.alerts.models import AlertRule
        from apps.assistant.alert_access import alert_id, edit_revision, visible_alerts
        from apps.core.report_access import visible_reports
        from apps.reports.models import Report

        with transaction.atomic():
            if tool == "create_alert":
                rule = AlertRule(org=studio.org, studio=studio, created_by=request.user)
            else:
                rule = visible_alerts(studio, request.user).select_for_update().filter(
                    pk=alert_id(args.get("alert_id")) or 0).first()
                if rule is None:
                    raise ActionFailed("Alert rule not found.")
            _authorize_action(request, tool, args)  # A rule lock may have waited for another save.
            if tool == "update_alert":
                if args.get("edit_revision") != edit_revision(rule):
                    raise ActionFailed("Alert settings changed. Use get_alert and propose again.")
                spec = _alert_fields(studio, args, rule)
            else:
                spec = _alert_fields(studio, args)
            if isinstance(spec, str):
                raise ActionFailed(spec.removeprefix("Error: "))
            fields, users = spec
            if "report" in fields and not visible_reports(request.user, Report.objects.filter(
                studio=studio, slug=fields["report"], present_in_scan=True, kind=Report.KIND_REPORT
            )).exists():
                raise ActionFailed("Report not found.")
            return _save_alert(request, rule, fields, users, "alert." + tool.split("_")[0], meta)
    raise ActionFailed(f"Unknown action '{tool}'.")
