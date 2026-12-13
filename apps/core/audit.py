"""The one way to write audit rows.

Request entry points :func:`audit` and :func:`audit_many`, and
:func:`audit_system` for the handful of events that happen with no request in
sight (for example, the nightly retention purge). All funnel
through the same redaction, size cap and category resolution, so "one table,
one write path" (see apps/core/models.py's AuditLog docstring) holds for
system rows too.

All entry points catch and log write failures. Most callers use best-effort
recording. Exports of personal data, audit logs and AI insights require a
receipt before releasing data. Erasure rolls back if recording fails.
"""
from __future__ import annotations

import logging

from django.db import connection, transaction

from apps.core.models import AuditLog
from apps.core.net import client_ip

logger = logging.getLogger(__name__)

#: Truncate HTTP_USER_AGENT to the column width -- a hostile or malformed
#: client sending a huge one must not become an oversized row.
_USER_AGENT_MAX = 256

#: A metadata dict serialized past this is a document, not a pointer. See
#: _cap_metadata.
_METADATA_MAX_BYTES = 4096

#: Any metadata key containing one of these (case-insensitively) gets its
#: value replaced with "[redacted]" -- belt-and-suspenders behind the
#: convention call sites already follow (token_suffix=link.token[-6:],
#: attempted=str(identifier)[:150]).
_SENSITIVE_KEY_MARKERS = (
    "password", "passwd", "secret", "token", "authorization", "cookie", "key", "credential",
)


def _is_sensitive_key(key: str, value) -> bool:
    lowered = str(key).lower()
    # Only the share policy flag and the documented six-character suffix.
    if lowered == "require_password" and isinstance(value, bool):
        return False
    if lowered == "token_suffix" and isinstance(value, str) and len(value) == 6:
        return False
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def _redact_metadata(value, depth=0):
    """Scrub JSON containers without modifying the caller's data."""
    if depth > 10:
        return "[truncated]"
    if isinstance(value, dict):
        return {
            key: "[redacted]" if _is_sensitive_key(key, item) else _redact_metadata(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_redact_metadata(item, depth + 1) for item in value]
    return value


def _cap_metadata(metadata: dict) -> dict:
    """An audit row is a pointer, not a document store. Metadata serialized
    past ``_METADATA_MAX_BYTES`` is replaced with a truncation marker plus as
    many of the original (already-redacted) keys as fit the budget, in their
    original order -- so the row still says *something* about what happened.
    """
    import json

    try:
        encoded = json.dumps(metadata, default=str)
    except (TypeError, ValueError):
        return {"_truncated": True}
    if len(encoded.encode("utf-8")) <= _METADATA_MAX_BYTES:
        return metadata

    capped: dict = {"_truncated": True}
    for k, v in metadata.items():
        candidate = {**capped, k: v}
        try:
            size = len(json.dumps(candidate, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            continue
        if size > _METADATA_MAX_BYTES:
            continue  # this one key doesn't fit; a later, smaller one might
        capped = candidate
    return capped


def _prepare_metadata(metadata: dict, api_key_id=None) -> dict:
    cleaned = _redact_metadata(metadata)
    if api_key_id is not None:
        # Keep trusted attribution first so it survives truncation.
        cleaned.pop("api_key", None)
        cleaned = {"api_key": api_key_id, **cleaned}
    return _cap_metadata(cleaned)


def _insert(**values):
    # A rejected INSERT must not leave the caller's transaction aborted.
    # Autocommit already isolates a single statement.
    if connection.in_atomic_block:
        with transaction.atomic():
            return AuditLog.objects.create(**values)
    return AuditLog.objects.create(**values)


def _resolve_category(action: str) -> str:
    from django.conf import settings

    from apps.core.audit_actions import category_for

    # DEBUG only: an unregistered action raises here, before anything is
    # written, so a new call site is caught the first time a developer
    # exercises it. In production the registry's prefix fallback answers
    # instead and the row still gets written -- see audit_actions.category_for.
    return category_for(action, debug=settings.DEBUG)


def audit(
    request, action: str, target=None, org=None, actor=None,
    outcome: str = "success", **metadata,
) -> AuditLog | None:
    """Record an action tied to a request.

    ``target`` may be any model instance (its label/pk are stored) or None.
    ``org`` defaults to ``request.org`` when a permission decorator has
    resolved one. ``outcome`` is ``success`` (default), ``denied`` (a refusal
    -- SSO, a policy check), or ``failure`` (attempted, did not complete).
    Extra kwargs land in the JSON metadata column, after redaction.

    ``actor`` overrides ``request.user``, which is needed for exactly one case:
    the ``user_logged_in`` signal fires while the request is still mid-login, so
    ``request.user`` is not reliably the person who just authenticated. Passing
    it explicitly is better than a receiver mutating the request.

    Returns ``None`` (rather than raising) if the row could not be written --
    see the module docstring.
    """
    # Category resolution happens before the try below, deliberately: in
    # DEBUG it can raise on an unregistered action, and that is meant to
    # reach the developer, not be swallowed as "recording must never break
    # the request" -- see _resolve_category and audit_actions.category_for.
    category = _resolve_category(action)

    try:
        context = _request_context(request, org=org, actor=actor)
        metadata = _prepare_metadata(metadata, context.pop("api_key_id"))
        return _insert(**_request_values(
            context, action, category, target, outcome, metadata,
        ))
    except Exception:  # noqa: BLE001 - recording must never break the request
        logger.exception("audit() failed to record action=%s", action)
        return None


def _request_context(request, *, org=None, actor=None):
    """Resolve request attribution once for one audit operation."""
    from apps.core import impersonation  # circular at module scope

    user = actor if actor is not None else getattr(request, "user", None)
    if user is not None and not user.is_authenticated:
        user = None
    meta = getattr(request, "META", None) or {}
    api_key = getattr(request, "api_key", None)
    return {
        "org": org if org is not None else getattr(request, "org", None),
        "actor": user,
        "impersonator": impersonation.operator_of(request),
        "ip": client_ip(request),
        "user_agent": str(meta.get("HTTP_USER_AGENT", "") or "")[:_USER_AGENT_MAX],
        "api_key_id": api_key.pk if api_key is not None else None,
    }


def _request_values(context, action, category, target, outcome, metadata):
    """The same row preparation for single and batched request events."""
    return {
        **context,
        "action": action, "category": category, "outcome": outcome,
        "target_type": target._meta.label_lower if target is not None else "",
        "target_id": str(target.pk) if target is not None else "",
        "metadata": metadata.copy(),
    }


def audit_many(request, action: str, targets, *, org=None, actor=None,
               outcome: str = "success", **metadata) -> list[AuditLog] | None:
    """Record one same-action event per target with shared request attribution.

    Each row keeps its own target, category and prepared metadata. Inserts use
    batches of 250; an audit failure rolls back the audit operation's savepoint,
    preserving the surrounding business transaction's best-effort contract.
    """
    category = _resolve_category(action)
    try:
        targets = list(targets)
        if not targets:
            return []
        context = _request_context(request, org=org, actor=actor)
        metadata = _prepare_metadata(metadata, context.pop("api_key_id"))
        rows = [AuditLog(**_request_values(
            context, action, category, target, outcome, metadata,
        )) for target in targets]
        with transaction.atomic():
            return AuditLog.objects.bulk_create(rows, batch_size=250)
    except Exception:  # noqa: BLE001 - recording must never break the request
        logger.exception("audit_many() failed to record action=%s", action)
        return None


def audit_system(action: str, org=None, outcome: str = "success", **metadata) -> AuditLog | None:
    """Record an event with no request behind it, such as the nightly
    retention purge's summary row.

    ``actor``/``impersonator``/``ip``/``user_agent`` are all empty -- an
    honest "the instance did this" rather than a manufactured user.
    ``apps.core.auth_events`` drops request-less auth signals because "the row
    would say nothing"; these rows are the deliberate exception, where the
    action name itself is the whole payload.
    """
    category = _resolve_category(action)
    try:
        return _insert(
            org=org,
            actor=None,
            impersonator=None,
            action=action,
            category=category,
            outcome=outcome,
            target_type="",
            target_id="",
            metadata=_prepare_metadata(metadata),
            ip=None,
            user_agent="",
        )
    except Exception:  # noqa: BLE001 - recording must never break the caller
        logger.exception("audit_system() failed to record action=%s", action)
        return None
