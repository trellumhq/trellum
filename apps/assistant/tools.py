"""AI assistant tools — scoped reads, private source and shared proposals.

Ported from the legacy single-tenant portal, which read the single
project root the portal process was started in; here every tool is bound to
the studio the conversation belongs to (:class:`AssistantToolbox`), so the
assistant can only ever see output the requesting user already has viewer
access to.

Read tools:
  list_reports        the studio's report index
  get_report_details  one report's charts, datasets, validation, link
  query_report_data   filter/aggregate a report's already-built data.json
  read_doc            read report/project docs inside the studio (allowlist)
  list_alerts/get_alert  discover and inspect accessible alert settings
  check_repo_changes  what the portal would publish from git (developers)

Shared actions (``mutates: True``) write a ``ProposedAction`` for the user to
approve in the panel (:mod:`apps.assistant.actions`). Private source writes
are separately classified and atomically saved under the conversation lease.
Every catalogue entry carries ``mutates``
and the ``role`` it needs; :meth:`AssistantToolbox.allowed` is the one
predicate that decides what a caller sees and may call.
"""
from __future__ import annotations

import json
import re
from collections import OrderedDict
from functools import cached_property
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode

from apps.assistant.actions import rank
from apps.core import roles

_DATA_DISPLAY_CAP = 50
_MAX_DATA_BYTES = 80 * 1024 * 1024  # refuse to load data.json bigger than this
_READ_MAX_CHARS = 20_000
#: How many parsed data files one turn may hold at once. Parsing costs roughly
#: 12 ms/MB and the same file is wanted by the catalog, by get_report_details
#: and by every query_report_data call in the turn, so caching pays for itself
#: on the second read. Four is enough for a question that compares a couple of
#: reports without letting a thirty-step tool loop pin every report it touched.
_PARSE_CACHE_ENTRIES = 4

#: Paths inside the studio project the assistant may read.
#: Paths inside the studio project the assistant may read on demand.
#:
#: This is a permission boundary, not an index. On a git-synced studio the
#: sparse checkout only ever materializes ``reports/`` and the named
#: project-root files, so most of what is permitted here simply will not
#: exist — which is fine (``read_doc`` says "file not found") and is why
#: nothing is force-fed into the prompt from these paths.
READ_ALLOWLIST = (
    "reports",
    "metrics.yaml",
    "assistant.md",
    "project_context",
    ".cursor/rules",
    "README.md",
)

_SLUG_RE = re.compile(r"[A-Za-z0-9_\-]+")


# ---------------------------------------------------------------------------
# Tool schemas (unchanged from the legacy portal — the prompt depends on them)
# ---------------------------------------------------------------------------

#: The fields of an alert rule, shared by create_alert and update_alert.
_ALERT_PROPERTIES = {
    "name": {"type": "string", "description": "A short label for the rule, e.g. 'Paid revenue watch'"},
    "report": {"type": "string", "description": "Slug of the report to watch (one report per rule)"},
    "instructions": {
        "type": "string",
        "description": (
            "Plain language for the evaluator: what to look at and when to speak up. "
            "Carry the conversation's context into it -- the report, the filters, the "
            "dimension and the numbers just discussed -- e.g. 'Paid revenue in DE was "
            "12.4k on 2026-09-07; tell me if it drops more than 10% week on week, or if "
            "organic falls while paid holds.' Empty means 'tell me if anything looks off'."
        ),
    },
    "trigger": {
        "type": "string", "enum": ["after_build", "schedule"],
        "description": (
            "after_build (default): evaluate after every successful build of the report, "
            "which is when its data changes. schedule: on the cadence fields below."
        ),
    },
    "freq": {
        "type": "string", "enum": ["hourly", "daily", "weekdays", "weekly", "monthly"],
        "description": "Cadence when trigger is schedule (default daily)",
    },
    "send_hour": {"type": "integer", "description": "Hour 0-23 for the schedule (default 8; ignored for hourly)"},
    "send_minute": {"type": "integer", "description": "Minute 0-59 for the schedule (default 0)"},
    "weekday": {"type": "integer", "description": "0 = Monday … 6 = Sunday, for weekly"},
    "month_day": {"type": "integer", "description": "1-28, for monthly"},
    "timezone": {"type": "string", "description": "IANA zone the schedule is read in, e.g. Europe/Amsterdam (default UTC)"},
    "recipient_roles": {
        "type": "array", "items": {"type": "string", "enum": ["admins", "developers", "everyone"]},
        "description": "Role chips: every current member of this studio with that role",
    },
    "recipient_emails": {
        "type": "array", "items": {"type": "string"},
        "description": "Individual recipients by email. Each must already be a member of this studio; an unknown address fails the call.",
    },
    "cooldown_hours": {
        "type": "integer",
        "description": "Minimum hours since accepted delivery (default 24); evaluation continues during cooldown",
    },
    "notification_policy": {
        "type": "string", "enum": ["repeat", "transition"],
        "description": "repeat (default): while met, send after cooldown; transition: once per condition episode",
    },
}

TOOL_SCHEMAS = [
    {
        "name": "list_reports",
        "description": (
            "List every report available in this studio: slug, name, category, "
            "description, last run status and the link path. "
            "Use this to find permitted built reports when the report catalog is unavailable or stale, "
            "including when there is no authorized warehouse. The inventory can identify candidates "
            "but does not settle the user's intended metric, product, funnel, or date range. "
            "Link a report in your reply as [Name](<link>) using the absolute link the tool returns "
            "(/s/<org>/<studio>/r/<slug>/)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Optional category filter (exact match)"},
            },
        },
        "mutates": False,
        "role": roles.VIEWER,
    },
    {
        "name": "get_report_details",
        "description": (
            "Inspect one report: its sections, every chart (title, type, which "
            "dataset it reads), every dataset (id, row count, columns), "
            "validation state and last run. Use this to answer 'what does "
            "report X show' or to find which dataset_id holds the data you "
            "need before calling query_report_data."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Report slug, e.g. 'payer-churn-analysis'"},
            },
            "required": ["slug"],
        },
        "mutates": False,
        "role": roles.VIEWER,
    },
    {
        "name": "query_report_data",
        "description": (
            "Read actual numbers from a report's already-built output (no "
            "database hit, instant). Loads the named dataset from the report's "
            "data.json, optionally filters rows, then aggregates. Resolve the requested metric, scope, "
            "and period before calling. Snapshot coverage is not the requested period. This tool reads "
            "a report snapshot, not current database contents. For live data, discover "
            "authorized sources with list_data_sources when that tool is available. "
            "Returns a markdown table (max 50 rows). Note: for chunked "
            "datasets only the inline (most recent) months are available."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Slug of a built report from the report catalog. For a PostgreSQL source, use query_source with its numeric source_id."},
                "dataset_id": {
                    "type": "string",
                    "description": (
                        "Dataset ID within the built report, as listed in its catalog "
                        "(e.g. 'payers_weekly') or a dotted path into a "
                        "custom dashboard data block (e.g. 'pulse.hourly_rev_gop3')"
                    ),
                },
                "group_by": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Columns to group by. Omit for overall totals.",
                },
                "metrics": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "agg": {"type": "string",
                                    "enum": ["sum", "mean", "count", "min", "max", "nunique"]},
                        },
                        "required": ["column"],
                    },
                    "description": "Metric columns to aggregate (default agg: sum). Omit to preview raw rows.",
                },
                "filters": {
                    "type": "object",
                    "description": (
                        "Optional equality filters: {column: [allowed values]}. "
                        "For date ranges use date_from/date_to."
                    ),
                },
                "date_column": {"type": "string", "description": "Column for date_from/date_to filtering"},
                "date_from": {"type": "string", "description": "Inclusive lower bound, YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "Inclusive upper bound, YYYY-MM-DD"},
                "sort_by": {"type": "string", "description": "Column to sort the result by (descending)"},
                "limit": {"type": "integer", "description": "Max rows returned (default 50)"},
            },
            "required": ["slug", "dataset_id"],
        },
        "mutates": False,
        "role": roles.VIEWER,
    },
    {
        "name": "read_doc",
        "description": (
            "Read a documentation or schema file from this studio's project "
            "(e.g. project_context/database_schema.md, a report's report.yaml "
            "or queries.py; metrics.yaml definitions for project-wide access). "
            "Use to check table/column definitions before writing SQL, or to "
            "explain how a report computes a metric. Metric SQL requires source sharing."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the studio project root"},
            },
            "required": ["path"],
        },
        "mutates": False,
        "role": roles.VIEWER,
    },
    {
        "name": "list_alerts",
        "description": "Find alerts by report slug/name or rule name. Returns all matching identities (up to 25); ask the user to select when names are duplicated. Use get_alert before an edit.",
        "input_schema": {"type": "object", "properties": {
            "report": {"type": "string", "description": "Report slug or name (case-insensitive exact match)"},
            "name": {"type": "string", "description": "Rule name contains (case-insensitive)"},
        }},
        "mutates": False, "role": roles.VIEWER,
    },
    {
        "name": "get_alert",
        "description": "Read an accessible alert by stable ID, including settings, current edit_revision and detail link. Never guess IDs; find them with list_alerts.",
        "input_schema": {"type": "object", "properties": {
            "alert_id": {"type": "integer", "minimum": 1, "maximum": 9223372036854775807},
        }, "required": ["alert_id"]},
        "mutates": False, "role": roles.VIEWER,
    },
    {
        "name": "check_repo_changes",
        "description": (
            "What the portal would publish from this studio's git repository: "
            "the remote head it last saw and when, the reports and data-source "
            "declarations added, changed or removed since the last publish, "
            "the last publish and the last error. Reads what the last fetch "
            "recorded; it does not fetch. Call it before proposing "
            "publish_repo_changes, and to say how fresh that picture is."
        ),
        "input_schema": {"type": "object", "properties": {}},
        "mutates": False,
        "role": roles.DEVELOPER,
    },
    # ── Actions: proposed, never executed here ──────────────────────────
    {
        "name": "configure_data_source",
        "description": (
            "Propose binding new credentials to a data source the studio's "
            "repository declares (one whose reports are blocked on missing or "
            "failing credentials). The user types the secrets -- user name, "
            "password, key -- into the approval card; NEVER ask for them in "
            "chat and never pass them as arguments. Nothing changes until the "
            "user approves; after approval the portal saves the credentials, "
            "tests the connection and queues the reports that were waiting."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The data source name as declared (the catalog and get_report_details use it)"},
                "org_level": {
                    "type": "boolean",
                    "description": (
                        "Share the credentials with every studio in the organization "
                        "(organization admins only). Default false: this studio only."
                    ),
                },
            },
            "required": ["name"],
        },
        "mutates": True,
        "role": roles.ADMIN,
    },
    {
        "name": "test_data_source",
        "description": (
            "Propose re-running the connection test of a data source that "
            "already has credentials, and report the outcome. Useful after a "
            "warehouse outage or when a report says its source is failing."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The data source name as declared"},
            },
            "required": ["name"],
        },
        "mutates": True,
        "role": roles.DEVELOPER,
    },
    {
        "name": "run_report",
        "description": (
            "Propose building a report now instead of waiting for its "
            "schedule. Spends runner time and may query the warehouse, so it "
            "always waits for approval."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Report slug"},
            },
            "required": ["slug"],
        },
        "mutates": True,
        "role": roles.DEVELOPER,
    },
    {
        "name": "publish_repo_changes",
        "description": (
            "Propose publishing the repository changes the studio has fetched "
            "but not yet applied (manual publish mode). Optionally pin the "
            "reviewed remote commit and say whether changed reports rebuild."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "The remote commit sha that was reviewed; the publish is dropped if the branch moved past it"},
                "rebuild": {"type": "boolean", "description": "Rebuild the changed reports after publishing (default: the studio's setting)"},
            },
        },
        "mutates": True,
        "role": roles.DEVELOPER,
    },
    {
        "name": "create_alert",
        "description": (
            "Propose an alert rule. The portal re-reads the report on the trigger, "
            "judges the instructions against the data and emails the recipients only "
            "when there is something to say. Use it when the user wants to be told "
            "about something later -- 'watch this for me', 'tell me when X moves'. "
            "Put the specifics you just discussed into instructions; the user sees "
            "the rule as it will be saved on the approval card."
        ),
        "input_schema": {
            "type": "object",
            "properties": _ALERT_PROPERTIES,
            "required": ["name", "report", "instructions"],
        },
        "mutates": True,
        "role": roles.DEVELOPER,
    },
    {
        "name": "update_alert",
        "description": (
            "Propose changing an existing alert rule -- its id comes from a "
            "create_alert result or the Alerts page. Pass only the fields to change; "
            "the rest stay as they are. Discover the ID and edit_revision with list_alerts/get_alert; "
            "when several names match, ask the user which identity to edit."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"alert_id": {"type": "integer", "description": "The rule's id"},
                           "edit_revision": {"type": "string", "description": "Current edit token from get_alert or create/update result"}, **_ALERT_PROPERTIES},
            "required": ["alert_id", "edit_revision"],
        },
        "mutates": True,
        "role": roles.DEVELOPER,
    },
    {
        "name": "render_chart",
        "description": (
            "Attach an interactive chart (bar, line, area, stacked_bar, or doughnut) to your reply, "
            "plotted directly from a query result already returned in this conversation. "
            "Omit tool_result_id to use the most recent data query result. "
            "At most 2 charts per reply."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["bar", "line", "area", "stacked_bar", "doughnut"]},
                "title": {"type": "string"},
                "subtitle": {"type": "string"},
                "tool_result_id": {"type": "string", "description": "Optional tool_use_id of an earlier query result; defaults to the latest data read."},
                "x": {"type": "string", "description": "Category/x column (bar, line, area, stacked_bar)."},
                "y": {"type": "array", "items": {"type": "string"}, "description": "Numeric y column(s) (bar, line, area, stacked_bar)."},
                "y_labels": {"type": "array", "items": {"type": "string"}, "description": "Optional series labels matching y."},
                "stack_by": {"type": "string", "description": "Grouping column for long-format stacked_bar."},
                "label": {"type": "string", "description": "Slice label column (doughnut only)."},
                "value": {"type": "string", "description": "Numeric value column (doughnut or long-format stacked_bar)."},
                "horizontal": {"type": "boolean"},
                "stacked": {"type": "boolean"},
                "sort": {"type": "string", "enum": ["asc", "desc"]},
                "top_n": {"type": "integer", "minimum": 1, "maximum": 25},
                "normalize_toggle": {"type": "boolean"},
                "center_total": {"type": "boolean"},
                "center_label": {"type": "string"},
                "show_values": {"type": "boolean"},
                "currency": {"type": "string"},
                "y_format": {"type": "string", "enum": ["number", "currency", "percent", "ratio", "plain"]},
                "value_format": {"type": "string", "enum": ["number", "currency", "percent", "ratio", "plain"]},
            },
            "required": ["type", "title"],
        },
        "mutates": False,
        "role": roles.VIEWER,
    },
    {
        "name": "ask_clarification",
        "description": (
            "Call before offering selectable options to resolve material ambiguity in the metric, date "
            "range, denominator, funnel, data source, filter, or report. Combine unresolved decisions "
            "in one call with 1 to 4 questions and up to 4 concrete options each. Set choose_report=true "
            "in a studio conversation when the user needs to select a published report. Omit questions "
            "if only a report choice is needed. Use a brief "
            "lead-in in chat and leave the options in the interactive cards or report picker."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "description": "1 to 4 clarifying questions to render as interactive step cards.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "Optional short identifier (e.g. 'metric', 'period')."},
                            "header": {"type": "string", "description": "Optional short step tab title (e.g. 'Metric', 'Period')."},
                            "question": {"type": "string", "description": "Concise clarifying question."},
                            "options": {
                                "type": "array",
                                "description": "Up to 4 clickable choices; omit or leave empty for free-text input.",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "label": {"type": "string", "description": "Short choice label (e.g. 'Last 30 days', 'Gross revenue')."},
                                        "description": {"type": "string", "description": "Optional brief explanation of this option."},
                                    },
                                    "required": ["label"],
                                },
                            },
                        },
                        "required": ["question"],
                    },
                },
                "choose_report": {
                    "type": "boolean",
                    "description": "Set true in a studio-wide conversation when the user needs to pick a published report.",
                },
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional topic tags (e.g. 'metric', 'period', 'source', 'report').",
                },
            },
        },
        "mutates": False,
        "role": roles.VIEWER,
    },
]

from apps.assistant.source_tools import SOURCE_SCHEMAS

from apps.assistant.metric_tools import METRIC_SCHEMAS

from apps.assistant.authoring_tools import AUTHORING_SCHEMAS

from .repository_context import SCHEMAS as CONTEXT_SCHEMAS

TOOL_SCHEMAS += SOURCE_SCHEMAS + METRIC_SCHEMAS + AUTHORING_SCHEMAS + CONTEXT_SCHEMAS
_MUTATING = {s["name"] for s in TOOL_SCHEMAS if s["mutates"]}
_BY_NAME = {s["name"]: s for s in TOOL_SCHEMAS}
#: The keys the model providers accept; ``mutates`` / ``role`` are ours.
_SCHEMA_KEYS = ("name", "description", "input_schema")


def _cell(v) -> str:
    if v is None:
        return "NULL"
    s = str(v).replace("|", "\\|").replace("\n", " ")
    if len(s) > 80:
        s = s[:77] + "…"
    return s


def format_df_markdown(df, max_rows: int) -> str:
    if len(df) == 0:
        return "(query returned 0 rows)"
    show = df.head(max_rows)
    cols = list(show.columns)
    header = "| " + " | ".join(str(c) for c in cols) + " |"
    sep = "| " + " | ".join("---" for _ in cols) + " |"
    rows = ["| " + " | ".join(_cell(r[c]) for c in cols) + " |" for _, r in show.iterrows()]
    body = "\n".join([header, sep] + rows)
    if len(df) > max_rows:
        body += f"\n\n…({len(df) - max_rows} more rows not shown)"
    return body


# ---------------------------------------------------------------------------
# The studio-scoped toolbox
# ---------------------------------------------------------------------------

def unreadable_doc_path(toolbox, path):
    readable = f"reports/{toolbox.report_slug}" if toolbox.is_report_bound else ", ".join(READ_ALLOWLIST)
    return f"Error: '{path}' is outside the readable part of this studio. Readable prefixes: {readable}."


class AssistantToolbox:
    """Read tools, private source writes and shared proposals for one studio.

    A toolbox lives for exactly one turn, which is what makes its caches safe:
    they are bounded by the request rather than the process, and they cannot
    serve a stale read into a later turn.
    """

    def __init__(
        self, studio, share_report_source: bool = True, *,
        role: str = roles.VIEWER, may_write: bool = False, session=None,
        extra_tools=(), actor=None, scope: str = "full", report=None,
    ):
        self.studio = studio
        #: OrgAssistantConfig.share_report_source -- may read_doc send report
        #: source (report.yaml, queries) to the model provider?
        self.share_report_source = share_report_source
        self.actor = actor
        self.scope = scope
        self.report_id = getattr(report, "pk", None)
        self.report_slug = getattr(report, "slug", None)
        # Tools run in a worker thread with their own DB connection. Keep only
        # immutable ids/slugs here; access is re-read immediately before each
        # dispatch on the request thread.
        #: The caller's effective role: viewer | developer | admin | org_admin
        #: (an org admin passes "org_admin"; see actions.rank).
        self.role = role
        #: OrgAssistantConfig.actions_enabled. Without it no mutating tool is
        #: listed or callable, whatever the role.
        self.may_write = may_write
        #: The conversation a proposal belongs to; None where nothing can be
        #: proposed (the suggestions probe).
        self.session = session
        #: The proposal the LAST execute() created (its card payload), else
        #: None -- the same side channel as ``provenance``.
        self.proposal: dict | None = None
        self.source_access_card: dict | None = None
        self.latest_chart: dict | None = None
        self.latest_clarification: dict | None = None
        #: ``[(schema, handler), ...]`` a caller adds for one turn only, e.g.
        #: the alert evaluator's ``decide``. A handler takes the args dict and
        #: returns the result string; its result is not framed as data.
        self._extra: dict[str, tuple[dict, Callable[[dict], str]]] = {
            schema["name"]: (schema, handler) for schema, handler in extra_tools
        }
        self.base_path = f"/s/{studio.org.slug}/{studio.slug}/"
        #: Structured provenance of the LAST execute() call (contract §D.3),
        #: or None for tools that have none. ponytail: a side channel rather
        #: than changing execute()'s str return, which every caller relies on.
        self.provenance: dict | None = None
        self._reports: list[dict] | None = None
        self._parsed: OrderedDict[tuple, dict] = OrderedDict()
        self._files: dict[str, list[Path]] = {}
        self._access_prechecked = False
        self._executing_prechecked = False

    @property
    def is_report_bound(self) -> bool:
        return self.scope == "report"

    def _access_error(self, slug: str | None = None, *, force: bool = False) -> str | None:
        """Re-resolve access at each data boundary so revocation takes effect."""
        from .purposes import check_toolbox
        from django.core.exceptions import PermissionDenied
        prechecked = self._executing_prechecked and not force
        actor = self.actor
        if actor is not None and not prechecked:
            from django.contrib.auth import get_user_model

            actor = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
            if actor is None:
                return "This account can no longer access the assistant."
            self.actor = actor
        try:
            check_toolbox(self)
            if getattr(self, 'context_refs', None):
                from .context_refs import resolve
                resolve(self.context_refs, studio=self.studio, actor=actor, session=self.session)
        except PermissionDenied:
            return "Conversation context is no longer available."
        if actor is not None and self.scope == "full" and slug:
            from apps.core.report_access import (
                expiry_enforcement_block_reason, report_administrator,
                selected_report_access_block_reason,
            )
            from apps.reports.models import Report

            report = Report.objects.select_related("studio__org").filter(studio=self.studio, slug=slug).first()
            if report is not None:
                # Manual hiding historically omitted the catalog, while this
                # full-studio toolbox retained source/data access. Expiry is a
                # content cutoff; keep the manual setting's scope unchanged.
                if report.expires_at is not None and (
                    expiry_enforcement_block_reason()
                    or report.is_expired and not report_administrator(actor, report)
                ):
                    return "Report access is temporarily unavailable."
                if report.audience == Report.AUDIENCE_PRIVATE and selected_report_access_block_reason():
                    return "Private report access is temporarily unavailable."
        if prechecked:
            return None
        if actor is None:  # Trusted internal callers and existing unit tests.
            if self.is_report_bound and (not self.report_id or slug not in (None, self.report_slug)):
                return "This conversation cannot access that report."
            return None

        from apps.core.request_access import actor_studio_access
        from apps.core.report_access import (
            can_view_report,
            report_content_block_reason,
        )
        from apps.orgs.models import Organization, OrgAssistantConfig

        org = Organization.objects.filter(pk=self.studio.org_id, is_active=True).first()
        if org is None:
            return "This conversation's organization is no longer available."
        facts = actor_studio_access(actor, self.studio, org=org)
        current_role = "org_admin" if facts.is_org_admin else facts.role
        if rank(current_role) < rank(self.role):
            self.role = current_role
        if self.may_write and not OrgAssistantConfig.objects.filter(org=org, actions_enabled=True).exists():
            self.may_write = False
        if self.scope == "full":
            if facts.full:
                return None
            return "This conversation no longer has full studio access."
        if not self.is_report_bound or not self.report_id:
            return "This conversation has no accessible report."

        from apps.reports.models import Report

        report = Report.objects.filter(
            pk=self.report_id, studio=self.studio, present_in_scan=True,
        ).first()
        if report is None or report.slug != self.report_slug:
            return "This conversation's report is no longer available."
        if slug is not None and slug != report.slug:
            return "This conversation cannot access that report."
        if report_content_block_reason(actor, report):
            return "Selected report access is temporarily unavailable."
        if not can_view_report(actor, report):
            return "This conversation's report is no longer available."
        return None

    def link(self, slug: str, query: str = "") -> str:
        """Absolute portal path of a report, optionally with a filter query."""
        return f"{self.base_path}r/{slug}/" + (f"?{query}" if query else "")

    def report_name(self, slug: str) -> str:
        for r in self.reports():
            if r.get("slug") == slug:
                return r.get("name") or slug
        return slug

    @cached_property
    def repository_ready_for_tools(self):
        from apps.studios.repository_readiness import repository_ready
        return repository_ready(self.studio)

    def allowed(self, schema: dict) -> bool:
        """May this caller see and call the tool? Every tool needs its role
        (viewer for all reads but ``check_repo_changes``); a mutating one also
        needs actions on. Checked when the catalogue is listed and again when
        a call arrives."""
        from .purposes import tool_allowed
        if not tool_allowed(self, schema):
            return False
        from apps.assistant.authoring_tools import AUTHORING_NAMES, PRIVATE_WRITES, available as authoring_available
        from . import table_reports
        if schema.get("name") in AUTHORING_NAMES:
            if not authoring_available(self):
                return False
            if schema.get("mutates") and not self.repository_ready_for_tools:
                return False
        if schema.get("name") in PRIVATE_WRITES and getattr(self, "private_edit_needs_target", False):
            return False
        if schema.get("name") == "create_private_source" and getattr(self, "private_edit_work_id", None):
            return False
        if schema.get("name") == table_reports.NAME and not table_reports.enabled(self):
            return False
        from apps.assistant.metric_tools import METRIC_NAMES, available as metrics_available
        if schema.get("name") in METRIC_NAMES and not metrics_available(self):
            return False
        from .repository_context import NAMES as CONTEXT_NAMES, available as context_available
        if schema.get("name") in CONTEXT_NAMES and not context_available(self):
            return False
        from apps.assistant.source_tools import SOURCE_NAMES, available
        if schema.get("name") in SOURCE_NAMES and not available(self):
            return False
        if schema.get("name") in ("render_chart", "ask_clarification") and self.session is None:
            return False
        if rank(self.role) < rank(schema.get("role", roles.VIEWER)):
            return False
        if self.is_report_bound and schema.get("name") == "check_repo_changes":
            return False
        if not schema.get("mutates"):
            return True
        if self.is_report_bound and schema.get("name") != "run_report":
            return False
        return self.may_write

    @property
    def schemas(self) -> list[dict]:
        from . import authoring_tools, private_runtime, table_reports
        runtime_state = private_runtime.availability()
        runtime_active = bool(runtime_state.get("available"))
        target = getattr(self, "private_edit_work_id", None)
        needs_target = getattr(self, "private_edit_needs_target", False)
        out = []
        for s in TOOL_SCHEMAS + [schema for schema, _ in self._extra.values()]:
            if not self.allowed(s):
                continue
            item = {k: s[k] for k in _SCHEMA_KEYS}
            if not runtime_active and item["name"] in authoring_tools.PYTHON_EXECUTION_TOOLS:
                continue
            if not runtime_active and item["name"] in ("create_private_source", "append_private_source"):
                item["description"] = (
                    f"Save or revise a private Analysis document (kind: analysis article or presentation), "
                    f"which previews automatically. Private Python reports and analysis.py are unavailable "
                    f"({runtime_state['message']})."
                )
            if item["name"] in ("create_private_source", "append_private_source") and not table_reports.dataset_available(self):
                schema = item["input_schema"]
                item["input_schema"] = {**schema, "properties": {
                    key: value for key, value in schema["properties"].items() if key != "report_dataset"}}
            if target and item["name"] in authoring_tools.PRIVATE_WRITES:
                schema = item["input_schema"]
                props = schema["properties"]
                copy = item["name"] == authoring_tools.COPY_REPORT
                key = "destination_work_id" if copy else "work_id"
                item["input_schema"] = {**schema, "properties": {**props, key: {**props[key], "enum": [target]}}}
                if copy:
                    item["input_schema"]["required"] = [*schema["required"], key, "expected_destination_revision"]
                elif item["name"] == table_reports.NAME:
                    item["input_schema"]["required"] = ["work_id", "expected_revision"]
            if needs_target and item["name"] == "list_private_work":
                item["description"] += " Ask the user to select a report draft before making this edit."
            if runtime_active and item["name"] == "run_private_source":
                item["description"] = (
                    "Execute an exact saved private source revision in the isolated sandbox. "
                    "For kind='report', runs trellum.preview.build and automatically prepares an "
                    "interactive native preview in the Report pane. For kind='analysis', runs "
                    "analysis.py and returns validated analysis_result evidence. Never claim a "
                    "result before execution succeeds or retry an uncertain execution."
                )
            out.append(item)
        return out

    # ── one parse per file per turn ──────────────────────────────────────
    def read_data(self, f: Path) -> dict | None:
        """Parsed ``data.json``, or None if it is unreadable or too large.

        Keyed on size and mtime as well as path, so a rebuild landing
        mid-turn is picked up rather than served from the previous read.

        **The returned dict is shared** with every other caller this turn.
        Treat it as read-only; nothing here mutates it, and the dataframes
        built from it are copies.
        """
        if self.actor is not None:
            slug = next((slug for slug, files in self._files.items() if f in files), f.parent.name)
            if self._access_error(slug):
                return None
        if self.is_report_bound:
            try:
                f.resolve().relative_to(self._report_output(self.report_slug).resolve())
            except (ValueError, OSError, TypeError):
                return None
        try:
            st = f.stat()
        except OSError:
            return None
        if st.st_size > _MAX_DATA_BYTES:
            return None
        key = (str(f), st.st_mtime_ns, st.st_size)
        hit = self._parsed.get(key)
        if hit is not None:
            self._parsed.move_to_end(key)
            return hit
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        self._parsed[key] = data
        while len(self._parsed) > _PARSE_CACHE_ENTRIES:
            self._parsed.popitem(last=False)
        return data

    # ── paths ────────────────────────────────────────────────────────────
    @property
    def project_root(self) -> Path:
        return Path(self.studio.project_root)

    def _report_output(self, slug: str) -> Path:
        """Where this report's *served* output lives, on either backend.

        Through the storage layer, never the studio's own output directory:
        on the s3 backend that directory is the runner's write location, which
        on a web node is empty or stale — assistant must read exactly what serving
        reads.
        """
        error = self._access_error(slug)
        if error:
            raise PermissionError(error)

        from apps.core import storage

        return storage.output_root(self.studio, slug)

    def read_meta(self, slug: str) -> dict:
        from apps.core import storage

        if self._access_error(slug):
            return {}
        try:
            return storage.read_meta(self.studio, slug) or {}
        except Exception:
            return {}

    def data_files(self, slug: str) -> list[Path]:
        """data.json plus per-scope data_<scope>.json (chunk files excluded).

        Resolved once per slug per turn: the catalog, get_report_details and
        every query ask for the same slug, and on the s3 backend each ask is
        a storage lookup rather than a local stat.
        """
        if self._access_error(slug):
            return []
        cached = self._files.get(slug)
        if cached is not None:
            return cached
        out = self._report_output(slug)
        files = []
        if (out / "data.json").exists():
            files.append(out / "data.json")
        if out.is_dir():
            for p in sorted(out.glob("data_*.json")):
                if not p.name.startswith("data_chunk_"):
                    files.append(p)
        self._files[slug] = files
        return files

    # ── dispatch ─────────────────────────────────────────────────────────
    def execute(self, name: str, args: dict) -> str:
        from .purposes import check_toolbox
        from django.core.exceptions import PermissionDenied
        try:
            check_toolbox(self)
        except PermissionDenied:
            return "Error: Conversation authority changed."
        args = args or {}
        prechecked = self._access_prechecked
        self._access_prechecked = False
        error = None if prechecked else self._access_error(
            (args.get("slug") or "").strip() or None
        )
        if error:
            self.provenance = None
            return f"Error: {error}"
        fn = {
            "list_reports": self._list_reports,
            "get_report_details": self._get_report_details,
            "query_report_data": self._query_report_data,
            "read_doc": self._read_doc,
            "check_repo_changes": self._check_repo_changes,
            "list_alerts": self._list_alerts,
            "get_alert": self._get_alert,
            "render_chart": self._render_chart,
            "ask_clarification": self._ask_clarification,
        }.get(name)
        if name in _MUTATING:
            fn = lambda a, _n=name: self._propose(_n, a)  # noqa: E731
        elif name in self._extra:
            fn = self._extra[name][1]
        self.provenance = None
        self.proposal = None
        self.source_access_card = None
        self.source_pending = None
        self.private_draft = None
        self.latest_chart = None
        self.latest_clarification = None
        from apps.assistant.source_tools import SOURCE_NAMES, execute as execute_source
        if name in SOURCE_NAMES:
            fn = lambda a: execute_source(self, name, a)
        from apps.assistant.metric_tools import METRIC_NAMES, execute as execute_metric
        if name in METRIC_NAMES:
            fn = lambda a: execute_metric(self, name, a)
        from apps.assistant.authoring_tools import AUTHORING_NAMES, execute as execute_authoring
        if name in AUTHORING_NAMES:
            fn = lambda a: execute_authoring(self, name, a)
        from .repository_context import NAMES as CONTEXT_NAMES, execute as execute_context
        if name in CONTEXT_NAMES:
            fn = lambda a: execute_context(self, name, a)
        if fn is None:
            return f"Error: unknown tool '{name}'."
        schema = _BY_NAME.get(name) or (self._extra.get(name) or (None,))[0]
        if schema is not None and not self.allowed(schema):
            return f"Error: '{name}' is not available to you in this studio."
        self._executing_prechecked = prechecked
        try:
            from .turns import boundary
            boundary(self)
            result = fn(args)
            if not result.startswith("Error") and name not in AUTHORING_NAMES:
                from .authoring_access import reports_disclosed, remember
                if args.get("slug"):
                    reports_disclosed(self, [args["slug"]])
                if name in ("list_alerts", "get_alert", "check_repo_changes"):
                    remember(self, blocked="Private authoring cannot inherit this alert or repository context; use a new conversation.")
            boundary(self)
            return result
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            return "Error: " + (msg[:600] + "…" if len(msg) > 600 else msg)
        finally:
            self._executing_prechecked = False

    def authorize(self, args: dict) -> str | None:
        """Recheck access on the request thread immediately before dispatch."""
        args = args or {}
        error = self._access_error((args.get("slug") or "").strip() or None)
        self._access_prechecked = error is None
        return error

    def _render_chart(self, args: dict) -> str:
        from trellum.preview import PreviewError, build_inline_chart
        from . import answer_review

        transcript = (self.session.state or {}).get("transcript", []) if self.session is not None else []
        target_id = (args.get("tool_result_id") or "").strip()
        entry = None
        for item in reversed(transcript[-200:]):
            if item.get("role") != "tool" or not isinstance(item.get("provenance"), dict):
                continue
            prov = item["provenance"]
            if prov.get("status") != "answered" or not prov.get("columns") or prov.get("rows") is None:
                continue
            if not target_id or item.get("tool_use_id") == target_id:
                entry = item
                break
        if entry is None:
            return "Error: No answered query result is available to plot. Run a data query first."
        prov = entry["provenance"]
        ref = answer_review.reference(entry)
        kind = args.get("type")
        allowed = answer_review._CHART_TYPE_KEYS.get(kind, frozenset())
        spec = {k: v for k, v in args.items() if k in allowed and v is not None}
        if isinstance(spec.get("y"), str) and spec["y"].strip():
            spec["y"] = [spec["y"].strip()]
        try:
            compiled = build_inline_chart(
                spec,
                prov["columns"],
                prov["rows"],
                currency=(ref["context"].get("currency") if ref else prov.get("currency")),
            )
        except (PreviewError, ValueError) as exc:
            return f"Error: Invalid chart specification: {exc}"
        if ref:
            compiled["sourceSummary"] = answer_review.source_summary(ref["context"])
        if len(answer_review.encoded(compiled).encode()) > answer_review.MAX_CHARTS_BYTES:
            return "Error: Chart exceeds the byte limit; choose fewer rows or series."
        self.latest_chart = compiled
        return f"Inline chart attached: {args.get('title', 'Chart')}."

    def _ask_clarification(self, args: dict) -> str:
        args = args or {}
        raw_questions = args.get("questions")
        if raw_questions is None:
            raw_questions = []
        if not isinstance(raw_questions, list) or len(raw_questions) > 4:
            return "Error: Provide at most 4 clarification questions."

        cleaned_questions = []
        seen_ids = set()
        for idx, item in enumerate(raw_questions):
            if not isinstance(item, dict):
                return "Error: Each clarification question must be an object."
            question = item.get("question").strip() if isinstance(item.get("question"), str) else ""
            if not question or len(question) > 300:
                return "Error: Each clarification question needs non-empty question text (max 300 chars)."
            header_raw = item.get("header")
            header = header_raw.strip()[:48] if isinstance(header_raw, str) else ""

            id_raw = item.get("id")
            candidate = (id_raw.strip() if isinstance(id_raw, str) else "") or header
            norm = re.sub(r"[^a-zA-Z0-9_-]+", "_", candidate).strip("_")[:40]
            if not norm:
                qid = f"q_{idx + 1}"
            elif not norm[0].isascii() or not norm[0].isalpha():
                qid = f"q_{norm}"[:40]
            else:
                qid = norm
            base, suffix = qid[:35], idx + 1
            while qid in seen_ids:
                qid = f"{base}_{suffix}"
                suffix += 1
            seen_ids.add(qid)

            raw_opts = item.get("options")
            if raw_opts is None:
                raw_opts = []
            if not isinstance(raw_opts, list) or len(raw_opts) > 4:
                return "Error: Each clarification question may have at most 4 options."
            options = []
            for opt in raw_opts:
                if not isinstance(opt, dict):
                    return "Error: Each clarification option must be an object."
                label_raw = opt.get("label")
                label = label_raw.strip() if isinstance(label_raw, str) else ""
                if not label or len(label) > 100:
                    return "Error: Each clarification option needs a concise non-empty label (max 100 chars)."
                desc_raw = opt.get("description")
                desc = desc_raw.strip()[:200] if isinstance(desc_raw, str) else ""
                entry = {"label": label}
                if desc:
                    entry["description"] = desc
                options.append(entry)

            q_entry = {"id": qid, "question": question, "options": options}
            if header:
                q_entry["header"] = header
            cleaned_questions.append(q_entry)

        raw_fields = args.get("fields")
        fields = []
        if isinstance(raw_fields, list):
            seen_fields = set()
            for f in raw_fields:
                if not isinstance(f, str):
                    continue
                val = f.strip()
                if val and len(val) <= 40 and val not in seen_fields:
                    seen_fields.add(val)
                    fields.append(val)
                    if len(fields) >= 8:
                        break

        wants_report = bool(args.get("choose_report")) or ("report" in fields)
        can_select_report = (
            not self.is_report_bound
            and getattr(self.session, "purpose", None) in ("portal", "workspace")
        )
        if wants_report and can_select_report:
            if "report" not in fields:
                fields = [*fields[:7], "report"]
        else:
            fields = [f for f in fields if f != "report"]
            if wants_report and not cleaned_questions:
                return "Error: Report selection is only available in studio-wide conversations, not report-scoped ones."

        if not cleaned_questions and "report" not in fields:
            return "Error: Provide at least one question in questions (or set choose_report=true in a studio conversation)."

        payload = {"fields": fields, "questions": cleaned_questions}
        if len(json.dumps(payload, ensure_ascii=True).encode("utf-8")) > 8192:
            return "Error: Clarification payload exceeds the byte limit; shorten labels or descriptions."
        self.latest_clarification = payload
        msg = (
            "Clarification widget attached above the chat input. Finish your reply with a brief, "
            "friendly question in Markdown without repeating every option description verbatim."
        )
        if (
            self.actor is not None
            and getattr(self.session, "purpose", None) == "workspace"
            and rank(self.role) >= rank(roles.DEVELOPER)
            and not self.repository_ready_for_tools
        ):
            msg += (
                " If the user asked to create, save, or publish a report or analysis, also include "
                "one short sentence noting that saving or publishing requires a connected repository "
                "(using the Connect repository button in Chat) and that you can explore the data "
                "here in chat meanwhile."
            )
        return msg

    def _propose(self, name: str, args: dict) -> str:
        """The gate: a mutating call becomes a ``ProposedAction`` and the
        model is told to wait. The role is re-checked here, not only when
        the catalogue was listed, and once more when the user approves."""
        from django.utils import timezone

        from apps.assistant import actions
        from apps.assistant.models import ProposedAction

        schema = next(s for s in TOOL_SCHEMAS if s["name"] == name)
        if not self.allowed(schema) or self.session is None:
            return f"Error: '{name}' is not available to you in this studio."
        spec = actions.describe(self.studio, name, args, actor=self.actor)
        if isinstance(spec, str):
            return spec
        if rank(self.role) < rank(spec["required_role"]):
            label = {"org_admin": "organization admin"}
            return (
                f"Error: this needs the {label.get(spec['required_role'], spec['required_role'])} "
                f"role; the user is a {label.get(self.role, self.role)}."
            )
        # Ids only: this runs on the tool worker thread, and the session's
        # user is not loaded -- the request thread resolved everything else.
        row = ProposedAction.objects.create(
            session_id=self.session.pk, org_id=self.studio.org_id, studio_id=self.studio.pk,
            user_id=self.session.user_id, tool=name, summary=spec["summary"],
            arguments=spec["arguments"], secret_fields=spec["secret_fields"],
            required_role=spec["required_role"],
            expires_at=timezone.now() + ProposedAction.EXPIRY,
        )
        self.proposal = row.to_event()
        return (
            f"Proposed action #{row.pk}: {row.summary}. "
            "Waiting for the user's approval in the panel."
        )

    def frame(self, name: str, args: dict, result: str) -> str:
        """Wrap a tool result in ``<data source=…>`` before it reaches the model.

        Report output and project files are author-controlled text; the tag
        marks them as data the HEADER tells the model never to take
        instructions from. Errors are ours and go through untouched.
        """
        if result.startswith("Error") or name in self._extra:
            return result
        args = args or {}
        if name == "read_doc":
            source = f"file:{args.get('path') or ''}"
        elif name in {"find_context", "read_context"}:
            source = "repository-context"
        elif name in {s["name"] for s in AUTHORING_SCHEMAS}:
            source = "private-source"
        elif name == "list_reports":
            source = f"studio:{self.studio.slug}"
        elif name in ("list_alerts", "get_alert"):
            source = f"alerts:{self.studio.slug}"
        elif name == "check_repo_changes":
            source = f"repo:{self.studio.slug}"
        else:
            source = f"report:{args.get('slug') or ''}"
        return f'<data source="{source}">\n{result}\n</data>'

    # ── implementations ──────────────────────────────────────────────────
    def reports(self) -> list[dict]:
        """The studio's report registry, resolved once per turn (see __init__)."""
        if self._access_error():
            return []
        if self._reports is None:
            from django.utils import timezone

            from apps.reports.models import Report
            from apps.reports.registry_rows import all_rows
            from apps.core.report_access import regular_reports

            rows = Report.objects.filter(studio=self.studio, present_in_scan=True)
            if self.is_report_bound:
                rows = rows.filter(pk=self.report_id)
            reports = all_rows(regular_reports(rows), self.studio, self.studio.org, now=timezone.now())
            self._reports = (
                [report for report in reports if report.get("slug") == self.report_slug]
                if self.is_report_bound else reports
            )
        if not getattr(self, "_authoring_inventory_recorded", False):
            from .authoring_access import reports_disclosed
            reports_disclosed(self, [r["slug"] for r in self._reports])
            self._authoring_inventory_recorded = True
        return self._reports

    def capability_help(self) -> str:
        reads = [s["name"] for s in TOOL_SCHEMAS if not s["mutates"] and self.allowed(s)]
        writes = [s["name"] for s in TOOL_SCHEMAS if s["mutates"] and self.allowed(s)]
        scope = self.scope
        limits = []
        if self.actor is not None and not self.is_report_bound:
            from apps.core.request_access import actor_studio_access

            if not actor_studio_access(self.actor, self.studio).full:
                writes = []
                scope = "selected reports"
                limits.append("only currently selected reports are accessible")
        if rank(self.role) < rank(roles.DEVELOPER):
            limits.append("portal actions need developer or higher")
        if not self.may_write:
            limits.append("actions are disabled by organization policy or caller write scope")
        if self.is_report_bound:
            limits.append(f"only report {self.report_slug}; only run_report may mutate; open a studio conversation if you have full access to edit alerts")
        return (f"Role: {self.role}; scope: {scope}. Reads: {', '.join(reads)}. "
                f"Actions: {', '.join(writes) or 'none'}. Limits: {'; '.join(limits) or 'current role and scope apply'}.")

    def _alert_rows(self):
        from apps.assistant.alert_access import visible_alerts

        return visible_alerts(self.studio, self.actor, self.report_id if self.is_report_bound else None)

    def _list_alerts(self, args: dict) -> str:
        from django.db.models import Q
        from apps.assistant.alert_access import detail_url

        rows = self._alert_rows().select_related("report", "studio__org")
        for key in ("report", "name"):
            if key in args and (not isinstance(args[key], str) or len(args[key]) > 200):
                return f"Error: '{key}' must be a string of at most 200 characters."
        report = (args.get("report") or "").strip()
        name = (args.get("name") or "").strip()
        if report:
            rows = rows.filter(Q(report__slug__iexact=report) | Q(report__name__iexact=report))
        if name:
            rows = rows.filter(name__icontains=name)
        matches = list(rows.order_by("name", "report__slug", "pk")[:26])
        result = [{"alert_id": r.pk, "name": r.name, "report": r.report.slug,
                   "report_name": r.report.name, "enabled": r.enabled, "detail_url": detail_url(r)}
                  for r in matches[:25]]
        return json.dumps({"alerts": result, "truncated": len(matches) > 25}, ensure_ascii=False)

    def _get_alert(self, args: dict) -> str:
        from apps.alerts.models import AlertRun
        from apps.assistant.alert_access import alert_id, detail_url, edit_revision
        from apps.reports.views import _recipient_summary

        rule = self._alert_rows().select_related("report", "studio__org").filter(
            pk=alert_id(args.get("alert_id")) or 0).first()
        if rule is None:
            return "Error: alert rule not found."
        last = rule.runs.exclude(execution_mode=AlertRun.MODE_TEST).first()
        return json.dumps({
            "alert_id": rule.pk, "name": rule.name, "report": rule.report.slug,
            "report_name": rule.report.name, "enabled": rule.enabled,
            "instructions": rule.instructions[:4000], "trigger": rule.trigger,
            "schedule": {k: getattr(rule, k) for k in ("freq", "send_hour", "send_minute", "weekday", "month_day", "timezone")},
            "cooldown_hours": rule.cooldown_hours,
            "notification_policy": rule.notification_policy or "repeat",
            "recipients": _recipient_summary(rule)[:2000],
            "condition": last.condition if last else None,
            "interpretation": {k: str(v)[:1000] for k, v in (last.interpretation or {}).items()
                               if k in ("window", "timezone", "scope", "freshness")} if last else {},
            "evidence": [str(line)[:500] for line in ((last.evidence or {}).get("cited") or [])[:10]] if last else [],
            "detail_url": detail_url(rule), "edit_revision": edit_revision(rule),
            "condition_revision": rule.revision,
        }, ensure_ascii=False)

    def _list_reports(self, args: dict) -> str:
        reports = self.reports()
        category = (args.get("category") or "").strip()
        if category:
            reports = [r for r in reports if r.get("category") == category]
        if not reports:
            return "No reports matched."

        lines = [
            "| Slug | Name | Kind | Category | Last run | Status | Link | Description |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for r in sorted(reports, key=lambda r: (r.get("category") or "", r.get("slug") or "")):
            desc = (r.get("description") or "").replace("|", "\\|").replace("\n", " ")
            if len(desc) > 110:
                desc = desc[:107] + "…"
            lines.append(
                f"| {r.get('slug')} | {r.get('name')} | {r.get('kind', 'report')} | {r.get('category') or ''} "
                f"| {str(r.get('last_run') or '')[:16]} "
                f"| {r.get('last_status') or 'not_run'} | {self.link(r.get('slug') or '')} | {desc} |"
            )
        lines.append("")
        lines.append(
            "Link a report as [Name](Link) using the Link column verbatim. Reports "
            "with status 'not_run' have no built output yet — query_report_data "
            "won't work on those."
        )
        return "\n".join(lines)

    def _check_repo_changes(self, args: dict) -> str:
        """The git-status payload as prose: what is pending, and how fresh."""
        from apps.reports.views import git_status_payload

        st = git_status_payload(self.studio)
        if not st.get("configured"):
            return "Git sync is not configured for this studio: nothing is published from a repository."
        out = [f"Repository: {st['repo']} (branch {st['branch']}), publish mode: {st['publish_mode']}"]
        head = st["remote_sha"][:12] if st["remote_sha"] else "not fetched yet"
        out.append(f"Remote head: {head}"
                   + (f", checked {st['remote_checked_at']}" if st["remote_checked_at"] else ""))
        out.append(f"Last published: {st['last_published'] or 'never'}"
                   + (f" (at {st['last_synced_sha'][:12]})" if st["last_synced_sha"] else ""))
        if st["last_error"]:
            out.append(f"Last error: {st['last_error']}")
        if st["publishing"]:
            out.append("A publish is already requested and waits for the worker.")
        pending = st["pending"]
        if not pending:
            out.append("Pending: nothing -- the portal has published everything it fetched."
                       + (" In auto mode every fetch publishes itself."
                          if st["publish_mode"] == "auto" else ""))
            return "\n".join(out)
        commits = pending.get("commits") or []
        out.append(f"Pending since the last publish ({pending.get('commits_total') or len(commits)} commit(s)):")
        for kind in ("added", "modified", "removed"):
            names = (pending.get("reports") or {}).get(kind) or []
            if names:
                out.append(f"  reports {kind}: {', '.join(names)}")
        for kind in ("added", "changed", "removed"):
            names = (pending.get("datasources") or {}).get(kind) or []
            if names:
                out.append(f"  data sources {kind}: {', '.join(names)}")
        if pending.get("root_files"):
            out.append(f"  project files: {', '.join(pending['root_files'])}")
        for c in commits[:10]:
            out.append(f"  {(c.get('sha') or '')[:8]} {c.get('message') or ''} ({c.get('author') or ''})")
        for w in pending.get("warnings") or []:
            out.append(f"  warning: {w}")
        if pending.get("initial"):
            out.append("  (first publish: everything in the repository is new)")
        if pending.get("rewritten"):
            out.append("  (history was rewritten; this lists the whole tree)")
        out.append("publish_repo_changes publishes this at that head (write scope, manual mode).")
        return "\n".join(out)

    def _get_report_details(self, args: dict) -> str:
        slug = (args.get("slug") or "").strip()
        if not _SLUG_RE.fullmatch(slug):
            return f"Error: invalid slug '{slug}'."
        meta = self.read_meta(slug)
        if not meta:
            return (
                f"Error: no metadata for report '{slug}'. Check the slug with "
                "list_reports; the report may never have been run."
            )

        details = meta.get("details") or {}
        val = (meta.get("validation") or {}).get("summary", {})
        mock = details.get("data_source") == "mock"
        self.provenance = {
            "report": slug,
            "report_name": self.report_name(slug),
            "built_at": meta.get("last_run"),
            "link": self.link(slug),
            "validation": {"fail": val.get("fail", 0), "warn": val.get("warn", 0)},
            "mock": mock,
        }
        out = [f"# Report: {self.report_name(slug)} (slug `{slug}`)"]
        out.append(
            f"Last run: {meta.get('last_run')} — status: {meta.get('last_status')}"
            + (" — DATA IS MOCK (test run), numbers are synthetic!" if mock else "")
        )
        out.append(f"Link: {self.link(slug)}")
        out.append(
            f"Validation: {val.get('fail', 0)} fail / {val.get('warn', 0)} warn "
            f"/ {val.get('suppressed', 0)} suppressed"
        )

        datasets = details.get("datasets") or []
        if datasets:
            out.append("\n## Datasets")
            out.append("| id | rows | columns | scope |")
            out.append("| --- | --- | --- | --- |")
            for d in datasets:
                out.append(
                    f"| {d.get('id')} | {d.get('rows'):,} | {d.get('columns')} "
                    f"| {d.get('scope') or ''} |"
                )

        cols_by_ds: dict[str, list[str]] = {}
        for f in self.data_files(slug):
            data = self.read_data(f)
            if data is None:
                continue
            for k, v in data.items():
                if k.startswith("_ds_") and isinstance(v, dict) and "_cols" in v:
                    cols_by_ds.setdefault(k[4:], v["_cols"])
                elif not k.startswith("_") and isinstance(v, dict):
                    for sub, rows in v.items():
                        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                            cols_by_ds.setdefault(f"{k}.{sub}", list(map(str, rows[0].keys())))
        if cols_by_ds:
            out.append("\n## Dataset columns")
            for ds_id, cols in sorted(cols_by_ds.items()):
                out.append(f"- `{ds_id}`: {', '.join(cols)}")

        matrix = details.get("filter_matrix") or []
        if matrix:
            out.append("\n## Charts")
            out.append("| Section | Chart | Type | dataset_id |")
            out.append("| --- | --- | --- | --- |")
            for m in matrix:
                title = (m.get("chart_title") or "").replace("|", "\\|")
                out.append(
                    f"| {m.get('section') or ''} | {title} | {m.get('chart_kind')} "
                    f"| {m.get('dataset_id')} |"
                )
        return "\n".join(out)

    # data.json loading ---------------------------------------------------
    @staticmethod
    def _decode_dataset(payload: dict):
        """Columnar ``_ds_*`` payload → pandas DataFrame."""
        import pandas as pd

        cols = payload.get("_cols") or []
        rows = payload.get("_data") or []
        dct = payload.get("_dict") or {}
        df = pd.DataFrame(rows, columns=cols)
        for col, values in dct.items():
            if col in df.columns:
                lookup = pd.Series(values)
                df[col] = df[col].map(
                    lambda i, lk=lookup: lk.iloc[i]
                    if isinstance(i, int) and 0 <= i < len(lk) else i
                )
        return df

    @staticmethod
    def _custom_records(data: dict, dataset_id: str):
        """Resolve a dotted path (e.g. 'pulse.hourly_rev') to a record list."""
        node = data
        for part in dataset_id.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return None
        if isinstance(node, list) and node and isinstance(node[0], dict):
            return node
        return None

    def load_dataset(self, slug: str, dataset_id: str):
        """(DataFrame, note) or (None, error string)."""
        import pandas as pd

        if not _SLUG_RE.fullmatch(slug or ""):
            return None, f"Error: invalid slug '{slug}'."
        files = self.data_files(slug)
        if not files:
            return None, (
                f"Error: report '{slug}' has no built output (data.json missing). "
                "It may never have been run."
            )
        key = f"_ds_{dataset_id}"
        for f in files:
            try:
                size = f.stat().st_size
            except OSError as e:
                return None, f"Error reading {f.name}: {e}"
            if size > _MAX_DATA_BYTES:
                return None, (
                    f"Error: {f.name} is {size // (1024 * 1024)} MB — too "
                    "large to load server-side. Open the report itself for this one."
                )
            data = self.read_data(f)
            if data is None:
                return None, f"Error: {f.name} could not be read as report data."
            if key in data:
                note = ""
                if dataset_id in (data.get("_chunk_manifests") or {}):
                    note = (
                        "Note: this dataset is chunked — only the most recent inline "
                        "months are loaded here; older periods live in chunk files."
                    )
                return self._decode_dataset(data[key]), note
            records = self._custom_records(data, dataset_id)
            if records is not None:
                return pd.DataFrame(records), ""

        available = set()
        for f in files:
            data = self.read_data(f)
            if data is None:
                continue
            available |= {k[4:] for k in data if k.startswith("_ds_")}
            for k, v in data.items():
                if k.startswith("_") or not isinstance(v, dict):
                    continue
                for sub, rows in v.items():
                    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                        available.add(f"{k}.{sub}")
        return None, (
            f"Error: dataset '{dataset_id}' not found in report '{slug}'. "
            f"Available datasets: {sorted(available) or 'none'}."
        )

    # links with filters applied ------------------------------------------
    def filter_bars(self, slug: str) -> list[dict]:
        """The report's FilterBars as the page registers them with url_sync.

        ``data.json["components"]`` holds every FilterBar's dataset_id, its
        filters (column + type) and propagate_to -- the same config the
        browser's URL sync serialises from, so a link built from it opens
        the report with exactly those controls set.
        """
        bars: dict[str, dict] = {}
        for f in self.data_files(slug):
            data = self.read_data(f) or {}
            for comp in (data.get("components") or {}).values():
                if isinstance(comp, dict) and comp.get("type") == "filter_bar":
                    bars.setdefault(str(comp.get("dataset_id")), comp)
        return list(bars.values())

    def query_link(self, slug: str, dataset_id: str, filters: dict,
                   date_col: str | None, date_from, date_to) -> str:
        """Report link carrying the query's filters in url_sync's format.

        Only columns that are actual FilterBar controls reaching this dataset
        become parameters (``column=value``; dropdown values joined with
        commas; date ranges as ``from..to``), prefixed ``<dsId>.`` only when
        the report has more than one bar -- exactly how the page writes them.
        """
        bars = self.filter_bars(slug)
        multi = len(bars) > 1
        params: list[tuple[str, str]] = []
        for bar in bars:
            bar_ds = str(bar.get("dataset_id"))
            controls = {c.get("column"): c.get("type") or "dropdown"
                        for c in bar.get("filters") or [] if isinstance(c, dict)}
            if bar_ds == dataset_id:
                reach = {col: col for col in controls}
            else:
                reach = (bar.get("propagate_to") or {}).get(dataset_id) or {}
            for bar_col, target_col in reach.items():
                ftype = controls.get(bar_col)
                if ftype is None:
                    continue
                key = f"{bar_ds}.{bar_col}" if multi else bar_col
                if target_col in filters:
                    vals = filters[target_col]
                    vals = vals if isinstance(vals, list) else [vals]
                    if not vals:
                        continue
                    value = ",".join(map(str, vals)) if ftype == "dropdown" else str(vals[0])
                    params.append((key, value))
                elif target_col == date_col and date_from and date_to and ftype == "date_range":
                    params.append((key, f"{date_from}..{date_to}"))
        return self.link(slug, urlencode(params, safe=",.:"))

    def _query_report_data(self, args: dict) -> str:
        slug = (args.get("slug") or "").strip()
        dataset_id = (args.get("dataset_id") or "").strip()
        if not slug or not dataset_id:
            return "Error: 'slug' and 'dataset_id' are required."

        date_col = args.get("date_column")
        if "date_from" in args or "date_to" in args:
            if not isinstance(date_col, str) or not date_col.strip():
                return "Error: date_column is required for date_from or date_to."
            for bound in ("date_from", "date_to"):
                if bound in args and (not isinstance(args[bound], str) or not args[bound].strip()):
                    return f"Error: {bound} must be a non-empty date string."

        from . import table_reports
        snapshot = None
        if getattr(self.session, "purpose", None) == "workspace" and table_reports.enabled(self):
            snapshot = table_reports.report_version(self.studio, slug)
        df, note = self.load_dataset(slug, dataset_id)
        if df is None:
            return note
        from apps.assistant.metric_tools import guard_report_aggregation
        limitation = guard_report_aggregation(self, slug, dataset_id, args)
        if limitation:
            self.provenance = None
            return limitation
        total_rows = len(df)
        # Filtering rebinds `df` rather than mutating it, so holding the
        # original costs nothing and saves the 0-row branch below from
        # re-reading and re-parsing the whole data.json once per filter
        # column just to report what the column contains.
        unfiltered = df

        filters = args.get("filters") or {}
        for col, allowed in filters.items():
            if col not in df.columns:
                return f"Error: filter column '{col}' not in dataset. Columns: {list(df.columns)}"
            if not isinstance(allowed, list):
                allowed = [allowed]
            df = df[df[col].astype(str).isin([str(v) for v in allowed])]

        date_from, date_to = args.get("date_from"), args.get("date_to")
        if date_col:
            if date_col not in df.columns:
                return f"Error: date_column '{date_col}' not in dataset."
            series = df[date_col].astype(str)
            if date_from:
                df = df[series >= str(date_from)]
                series = df[date_col].astype(str)
            if date_to:
                df = df[series <= str(date_to)]

        group_by = args.get("group_by") or []
        metrics = args.get("metrics") or []
        built_at = self.read_meta(slug).get("last_run")
        link = self.query_link(slug, dataset_id, filters, date_col, date_from, date_to)
        self.provenance = {
            "report": slug,
            "report_name": self.report_name(slug),
            "built_at": built_at,
            "dataset": dataset_id,
            "filters": {k: (v if isinstance(v, list) else [v]) for k, v in filters.items()},
            "date_range": (
                {"column": date_col, "from": date_from, "to": date_to} if date_col else None
            ),
            "group_by": list(group_by),
            "aggregate": [{"column": m.get("column"), "agg": m.get("agg", "sum")} for m in metrics],
            "rows_total": total_rows,
            "rows_after": len(df),
            "rows_returned": 0,
            "link": link,
        }

        if snapshot and table_reports.report_version(self.studio, slug) == snapshot:
            self.provenance["private_report_version"] = snapshot
            if all(column in df.columns for column in group_by):
                # pandas groupby excludes rows missing any grouping key.
                self.provenance["rows_grouped"] = int(df[group_by].notna().all(axis=1).sum()) if group_by else len(df)
        if df.empty:
            self.provenance.update(kind="report_query", status="answered", columns=list(df.columns),
                                   rows=[], truncated=False)
            from .answer_review import encoded
            if len(encoded(self.provenance).encode()) > 65536:
                self.provenance = None
                return "Error: Structured report evidence exceeds the result byte limit; narrow the query."
            self._pin_answer_report(slug)
            # Self-healing hint: tell the model what WOULD have matched so it
            # can correct the filter in one retry instead of giving up.
            hints = []
            if date_col and date_col in unfiltered.columns:
                spans = unfiltered[date_col].astype(str)
                hints.append(
                    f"'{date_col}' in this dataset actually spans {spans.min()} → "
                    f"{spans.max()} — retry within that range (use the max date "
                    "for 'latest')."
                )
            for col in (filters or {}):
                if col in unfiltered.columns:
                    vals = sorted(map(str, unfiltered[col].dropna().unique()))[:15]
                    hints.append(f"available '{col}' values include: {', '.join(vals)}")
            return (
                f"0 rows after filtering (dataset has {total_rows:,} rows total). "
                + " ".join(hints)
            )

        for col in group_by:
            if col not in df.columns:
                return f"Error: group_by column '{col}' not in dataset. Columns: {list(df.columns)}"
        for m in metrics:
            if m.get("column") not in df.columns:
                return f"Error: metric column '{m.get('column')}' not in dataset."

        if metrics:
            # All-NULL operands are missing evidence, not a measured zero.
            agg_spec = {m["column"]: ((lambda values: values.sum(min_count=1))
                                     if m.get("agg", "sum") == "sum" else m.get("agg")) for m in metrics}
            if group_by:
                result = df.groupby(group_by, observed=True).agg(agg_spec).reset_index()
            else:
                result = df.agg(agg_spec).to_frame().T
        elif group_by:
            result = df.groupby(group_by, observed=True).size().reset_index(name="row_count")
        else:
            result = df  # raw preview

        sort_by = args.get("sort_by")
        if sort_by and sort_by in result.columns:
            result = result.sort_values(sort_by, ascending=False)

        limit = min(int(args.get("limit") or _DATA_DISPLAY_CAP), 200)
        table = format_df_markdown(result, limit)
        self.provenance["rows_returned"] = min(len(result), limit)
        preview = result.head(limit)
        # pandas.to_json rounds floats by default. Preserve scalar values and
        # normalize missing cells explicitly before the canonical JSON encoding.
        cells = {"columns": list(preview.columns),
                 "data": preview.astype(object).where(preview.notna(), None).values.tolist()}
        self.provenance.update(kind="report_query", status="answered", columns=cells["columns"],
                               rows=cells["data"], truncated=len(result) > limit)
        from .answer_review import encoded
        try:
            evidence_size = len(encoded(self.provenance).encode())
        except (ValueError, TypeError, OverflowError):
            # Failed serialization must not leave non-JSON cells attached to
            # the transcript: its database save uses this same provenance.
            self.provenance = None
            return "Error: Report results contain values that cannot be represented as analytical evidence."
        if evidence_size > 65536:
            self.provenance = None
            return "Error: Structured report evidence exceeds the result byte limit; narrow the query."
        self._pin_answer_report(slug)
        header = (
            f"Dataset '{dataset_id}' of report '{slug}' (built {built_at or 'unknown'}) — "
            f"{total_rows:,} rows total, {len(df):,} after filters, {len(result):,} result row(s)."
        )
        if note:
            header += "\n" + note
        return (header + "\n\n" + table + f"\n\nLink (with these filters applied): {link}"
                + "\nStructured result cells: " + encoded({"columns": cells["columns"], "rows": cells["data"]}))

    def _pin_answer_report(self, slug):
        if self.session is not None:
            reports = set(self.session.state.get("_metric_reports", []))
            reports.add(slug)
            if len(reports) > 100:
                self.provenance = None
                raise ValueError("Start a new conversation; report evidence reached its authorization limit.")
            self.session.state["_metric_reports"] = sorted(reports)

    # read_doc ------------------------------------------------------------
    def _resolve_read_path(self, path: str) -> Path | None:
        root = self.project_root.resolve()
        p = (root / path).resolve()
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:
            return None
        if self.is_report_bound:
            allowed = f"reports/{self.report_slug}"
            return p if rel == allowed or rel.startswith(allowed + "/") else None
        for prefix in READ_ALLOWLIST:
            if rel == prefix or (prefix != "metrics.yaml" and rel.startswith(prefix + "/")):
                return p
        return None

    def _read_doc(self, args: dict) -> str:
        raw = (args.get("path") or "").strip()
        if not raw:
            return "Error: missing 'path' argument."
        if Path(raw).as_posix() == "metrics.yaml":
            from apps.assistant.metric_context import registry_text

            return registry_text(self, detail=True)
        p = self._resolve_read_path(raw)
        if p is None:
            return unreadable_doc_path(self, raw)
        rel = p.relative_to(self.project_root.resolve()).as_posix()
        source_report_slug = None
        if self.actor is not None and rel.startswith("reports/") and len(Path(rel).parts) > 2:
            # Source analyses can contain the report itself. Apply the same
            # availability boundary, including manifests whose slug differs
            # from their source directory, before returning any source bytes.
            from trellum.report_config import load_content_config
            from yaml import YAMLError

            directory = Path(rel).parts[1]
            source = self.project_root / "reports" / directory
            slug = directory
            if (source / "report.yaml").is_file():
                try:
                    slug = load_content_config(str(source)).get("slug", directory)
                except (OSError, ValueError, YAMLError):
                    return "Error: report source is unavailable."
            error = self._access_error(slug)
            if error:
                return f"Error: {error}"
            source_report_slug = slug
        if rel == "metrics.yaml":
            from apps.assistant.metric_context import registry_text

            return registry_text(self, detail=True)
        if not self.share_report_source and (rel == "reports" or rel.startswith("reports/")):
            return (
                "Error: reading report source is turned off for this organization "
                "(an org admin can enable 'Let the assistant read report source')."
            )
        if not p.exists():
            return f"Error: file not found: {raw}"
        if not p.is_file():
            return f"Error: not a file: {raw}"
        if source_report_slug:
            from apps.reports.quarantine import deny
            deny(self.studio, source_report_slug)
            from .authoring_access import reports_disclosed
            reports_disclosed(self, [source_report_slug], source=True)
        content = p.read_text(encoding="utf-8", errors="replace")
        if len(content) > _READ_MAX_CHARS:
            return (
                content[:_READ_MAX_CHARS]
                + f"\n\n... [truncated at {_READ_MAX_CHARS} chars, file is {len(content)}]"
            )
        return content
