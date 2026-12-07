"""Executed by manage.py shell inside the target portal's environment."""
import csv
import hashlib
import json
import os
from pathlib import Path

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.utils import timezone

from apps.assistant import context_refs, llm
from apps.assistant.insights_models import AssistantTurnLog
from apps.assistant.models import AssistantSession
from apps.assistant.preview_models import PreviewPreparation
from apps.assistant.publication_operation_models import PublicationOperation
from apps.assistant.run_models import AgentRun
from apps.assistant.source_models import SourceQuery
from apps.assistant.work_models import PrivateWork, WorkRevision
from apps.core.storage import output_root
from apps.reports.models import Report
from apps.studios.models import StudioMembership

params = json.loads(os.environ["LIVE_QA_AUDIT"])
with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SET TRANSACTION READ ONLY")
    cursor.execute("SET LOCAL statement_timeout = '8s'")
    report = Report.objects.get(
        studio__org__slug=params["org"], studio__slug=params["studio"], slug=params["report"]
    )
    studio = report.studio
    result = {}
    if params["mode"] in ("fixture", "published"):
        root = output_root(studio, report.slug)
        result["published"] = {
            "id": report.pk, "build": report.last_built_at,
            "files": {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in sorted(root.rglob("*")) if p.is_file()},
        }
        if params["mode"] == "fixture":
            cfg = studio.org.assistant_config
            config = llm.LLMConfig.for_org(studio.org)
            result["provider"] = {
                "provider": cfg.provider, "api": cfg.openai_api, "model": cfg.model,
                "enabled": cfg.enabled, "actions": cfg.actions_enabled,
                "rates": config.price() if config else None,
            }
            result["data"] = json.loads((root / "data.json").read_text())
            target = studio.data_sources.get(name=params["target_source"])
            path = (studio.project_root / target.config["path"]).resolve()
            if not path.is_relative_to(Path(studio.project_root).resolve()):
                raise ValueError("Targets fixture must be a local uploaded CSV")
            with path.open(newline="") as stream:
                result["targets"] = list(csv.DictReader(stream))
    elif params["mode"] == "creation":
        claim = params["claim"]
        key = claim["idempotency_key"]
        if claim["report_context"]:
            key = f"report-chat:{report.pk}:{key}"
        actor = int(claim["actor"])
        receipt = hashlib.sha256(repr([studio.org_id, actor, key]).encode()).hexdigest()
        result["sid"] = AssistantSession.objects.filter(
            studio=studio, org=studio.org, user_id=actor, purpose="workspace", creation_key=receipt
        ).values_list("pk", flat=True).first()
    else:
        result["sessions"] = {}
        for session in AssistantSession.objects.filter(
            studio=studio, org=studio.org, pk__in=params["ids"], purpose="workspace"
        ).select_related("user"):
            sid = session.pk
            work = PrivateWork.objects.filter(session_id=sid)
            resolved = []
            for ref in session.state.get("_turn_context_refs", []):
                try:
                    resolved.extend(context_refs.resolve([ref], studio=studio, actor=session.user, session=session))
                except PermissionDenied:
                    # A completed edit can make its input work reference historical.
                    resolved.append({"kind": ref["kind"], "revision": ref.get("revision"), "stale": True})
            result["sessions"][sid] = {
                "actor": session.user_id, "admin": session.user.is_superuser,
                "role": StudioMembership.objects.filter(studio=studio, user=session.user)
                        .values_list("role", flat=True).first(),
                "attached": session.state.get("_attached_context", []),
                "resolved": resolved,
                "busy": bool(session.in_flight_until and session.in_flight_until > timezone.now()),
                "pending": {k: session.state[k] for k in (
                    "_source_pending", "_private_run_pending", "_private_run_continuing"
                ) if session.state.get(k)},
                "users": [row.get("content") for row in session.transcript if row.get("role") == "user"],
                "source": list(SourceQuery.objects.filter(session_id=sid).order_by("accepted_at").values(
                    "id", "state", "kind", "grant__datasource__name", "sql", "result", "idempotency_key"
                )),
                "runs": list(AgentRun.objects.filter(session_id=sid).order_by("accepted_at").values(
                    "id", "kind", "state", "work_id", "input_revision_id", "output_revision_id", "idempotency_key"
                )),
                "work": list(work.values("id", "kept_revision_id", "kept_preview_id")),
                "revisions": list(WorkRevision.objects.filter(work__in=work).order_by("created_at").values(
                    "id", "work_id", "parent_id", "number", "source_hash", "source_kind", "provenance",
                    "snapshot_query_ids"
                )),
                "previews": list(PreviewPreparation.objects.filter(candidate__run__work__in=work)
                                 .order_by("accepted_at").values(
                    "id", "state", "message", "output__revision_id", "output__content_digest", "output__title"
                )),
                "publications": PublicationOperation.objects.filter(work__in=work).count(),
                "session_usage": session.usage,
                "usage": list(AssistantTurnLog.objects.filter(session_id=sid).order_by("id").values(
                    "id", "provider", "model", "trigger", "outcome", "request_id", "input_tokens",
                    "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd", "tool_names", "error_code"
                )),
            }
print(json.dumps(result, default=str))
