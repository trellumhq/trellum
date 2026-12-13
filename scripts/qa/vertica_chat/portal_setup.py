"""Register the retail fixture in the dedicated loopback-only QA demo.

Run on the Docker host with the lab's private connection JSON on stdin:
    python3 scripts/qa/vertica_chat/portal_setup.py < /path/to/connection.json

Both the warehouse and the operator's OpenAI-compatible model must already be
on the demo network. Registration runs the normal model capability probe
when Chat is not already verified.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


PROJECT = os.environ.get("TRELLUM_VERTICA_CHAT_PROJECT", "trellum-vertica-catalog-qa")
if PROJECT not in {"trellum-vertica-catalog-qa", "trellum-vertica-opencode-qa"}:
    raise SystemExit("Select a dedicated Vertica Chat QA project.")
WEB = f"{PROJECT}-web-1"
DB = f"{PROJECT}-db-1"
DEV_SETTINGS = "trellum_portal.settings.dev"
MODEL_URL = "http://catalog-model.local:11434/v1"
SOURCE = "retail_warehouse"
LEGACY_DESCRIPTION = (
    "Online retail sales for the United Kingdom in GBP. Gross revenue sums "
    "quantity times unit price for completed sales with positive quantities "
    "and prices. Use the actual sales date for today's total, with no comparison."
)
DESCRIPTION = LEGACY_DESCRIPTION.replace(
    "Online retail sales for the United Kingdom", "Online sales from a UK-based retailer"
)


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def reader_password(raw):
    try:
        reader = json.loads(raw)
    except (ValueError, UnicodeError):
        raise SystemExit("Pass the lab's reader connection JSON on stdin.") from None
    require(
        isinstance(reader, dict) and reader.get("database") == "trellumqa"
        and reader.get("user") == "qa_reader" and reader.get("tls_mode") == "disable"
        and isinstance(reader.get("password"), str)
        and bool(re.fullmatch(r"[a-f0-9]{48}", reader["password"])),
        "Expected the generated read-only retail lab connection.",
    )
    return reader["password"]


def inspect_service(container, service, volume, destination):
    try:
        info, = json.loads(subprocess.check_output(
            ["docker", "inspect", "--type", "container", container],
            stderr=subprocess.DEVNULL, timeout=10,
        ))
    except (OSError, subprocess.SubprocessError, ValueError):
        raise SystemExit(f"Could not inspect the dedicated demo's {service} container.") from None
    labels = info["Config"]["Labels"]
    require(
        info["State"]["Running"] and labels.get("com.docker.compose.project") == PROJECT
        and labels.get("com.docker.compose.service") == service
        and any(m["Type"] == "volume" and m["Name"] == f"{PROJECT}_{volume}"
                and m["Destination"] == destination for m in info["Mounts"]),
        "Expected running services with volumes dedicated to the catalog QA demo.",
    )
    return info


def host_setup(args, raw):
    web = inspect_service(WEB, "web", "trellum-data", "/data")
    db = inspect_service(DB, "db", "pg-data", "/var/lib/postgresql/data")
    network = f"{PROJECT}_default"
    db_ip = db["NetworkSettings"]["Networks"].get(network, {}).get("IPAddress")
    ports = [binding for bindings in web["NetworkSettings"]["Ports"].values()
             for binding in bindings or ()]
    require(
        bool(ports) and all(port["HostIp"] == "127.0.0.1" for port in ports)
        and not any(db["NetworkSettings"]["Ports"].values())
        and db_ip and network in web["NetworkSettings"]["Networks"],
        "Expected loopback web access and a private database on the catalog QA network.",
    )
    # Send the fixture marker and private DB address separately from the reader secret.
    return subprocess.run(
        ["docker", "exec", "-i", "-e", f"TRELLUM_VERTICA_CHAT_FIXTURE={PROJECT}",
         "-e", f"TRELLUM_VERTICA_CHAT_PROJECT={PROJECT}",
         "-e", f"TRELLUM_VERTICA_CHAT_DB_IP={db_ip}", WEB, "python", "-c", Path(__file__).read_text(), "--inside-demo",
         "--provider", args.provider, "--model", args.model],
        input=raw, timeout=60, check=False,
    ).returncode


def settings_reply(response, action, *, expected_status=200):
    """Report status and known form fields without echoing response bodies."""
    fields = {"__all__", "datasource", "revision", "approve_request", "audience",
              "ai_discoverable", "users", "groups", "enabled"}
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if response.status_code != expected_status:
        invalid = sorted(fields.intersection(payload.get("errors") or {}))
        detail = f"; check fields {', '.join(invalid)}" if invalid else ""
        raise SystemExit(f"{action} failed (HTTP {response.status_code}{detail}).")
    return payload


def grant_audit(studio, actor, target, action, **metadata):
    from apps.core.models import AuditLog

    return AuditLog.objects.filter(
        org=studio.org, actor=actor, target_type=target._meta.label_lower,
        target_id=str(target.pk), action=action, outcome="success", **{
            f"metadata__{key}": value for key, value in metadata.items()
        },
    ).order_by("-pk").first()


def configure_source_grant(studio, datasource, grant, admin, developer, viewer):
    from django.test import Client
    from django.urls import reverse

    from apps.assistant.source_access import actor_has_source_grant, supported_sources_queryset
    from apps.assistant.source_models import (
        SourceAccessRequest, SourceReadGrant, is_source_eligible, source_wildcard_targets,
    )
    from apps.core.request_access import actor_studio_access

    scopes = dict(org_slug=studio.org.slug, studio_slug=studio.slug)
    targets = source_wildcard_targets(datasource.type)
    principals = {admin.pk, developer.pk}
    action = "assistant.source_grant.update"
    grant_receipt = None
    request_id = None
    if grant is not None:
        require(grant.enabled and not grant.all_members and not grant.groups.exists()
                and set(grant.users.values_list("pk", flat=True)) == principals,
                "Existing warehouse grant differs from the expected fixture. Use a fresh demo.")
        grant_receipt = grant_audit(
            studio, admin, grant, action, source_id=datasource.pk, revision=grant.revision,
            enabled=True, all_members=False,
        )
        if grant_receipt:
            require(datasource.ai_discoverable and grant.relations == targets and grant.all_members is False,
                    "Audited warehouse grant settings differ from the expected fixture. Use a fresh demo.")
        else:
            require(not datasource.ai_discoverable and grant.revision == 1
                    and grant.relations == [] and grant.all_members is None
                    and not SourceAccessRequest.objects.filter(studio=studio, datasource=datasource).exists(),
                    "Existing unaudited warehouse grant is outside the legacy fixture. Use a fresh demo.")
    else:
        developer_client = Client()
        developer_client.force_login(developer)
        reply = settings_reply(developer_client.post(
            reverse("studio-assistant-source-access-requests", kwargs=scopes),
            {"datasource_name": datasource.name, "reason": "Run the local retail warehouse Chat qualification."},
            content_type="application/json", HTTP_HOST="127.0.0.1",
        ), "Developer warehouse access request", expected_status=201)
        request_id = reply.get("id")
        require(bool(request_id), "The developer access request response has no receipt.")

    if grant_receipt is None:
        admin_client = Client()
        admin_client.force_login(admin)
        reply = settings_reply(admin_client.post(
            reverse("studio-ai-sources", kwargs=scopes),
            {
                "datasource": datasource.pk,
                "revision": grant.revision if grant else 0,
                "approve_request": request_id or "",
                "audience": "selected",
                "ai_discoverable": "true",
                "users": sorted(principals),
                "enabled": "on",
            },
            HTTP_X_TRELLUM_FORM="1", HTTP_HOST="127.0.0.1",
        ), "Warehouse source settings save")
        require(reply.get("ok") is True, "The warehouse source settings save returned no success receipt.")
        grant = SourceReadGrant.objects.get(studio=studio, datasource=datasource)
        require(reply.get("values", {}).get("revision") == grant.revision,
                "The warehouse source settings receipt does not match the saved revision.")
        grant_receipt = grant_audit(
            studio, admin, grant, action, source_id=datasource.pk, revision=grant.revision,
            enabled=True, all_members=False,
        )
        require(grant_receipt is not None, "Missing audit receipt for the warehouse source settings save.")

    if request_id:
        access_request = SourceAccessRequest.objects.filter(
            pk=request_id, studio=studio, datasource=datasource, requester=developer,
            status=SourceAccessRequest.APPROVED, decided_by=admin,
        ).first()
        require(access_request is not None and grant_audit(
            studio, developer, access_request, "datasource.access_request.create",
            source_id=datasource.pk, requester_id=developer.pk,
        ) and grant_audit(
            studio, admin, access_request, "datasource.access_request.approve",
            source_id=datasource.pk, requester_id=developer.pk,
        ), "The developer access request is missing its submission or approval audit receipt.")

    datasource.refresh_from_db(fields=["ai_discoverable"])
    require(datasource.ai_discoverable and grant.enabled and grant.all_members is False
            and grant.relations == targets and not grant.groups.exists()
            and set(grant.users.values_list("pk", flat=True)) == principals,
            "The warehouse settings did not save exactly the expected people and scope.")
    require(actor_has_source_grant(studio, admin, datasource)
            and actor_has_source_grant(studio, developer, datasource)
            and not actor_has_source_grant(studio, viewer, datasource),
            "Effective warehouse access must include only the fixture admin and developer.")
    viewer_access = actor_studio_access(viewer, studio)
    require(viewer_access.role and viewer_access.full
            and supported_sources_queryset(studio).exclude(ai_discoverable=False).filter(pk=datasource.pk).exists()
            and is_source_eligible(datasource, studio=studio),
            "The warehouse must be eligible for the viewer to request in Chat.")
    require(not SourceReadGrant.objects.filter(studio=studio).exclude(datasource=datasource).exists(),
            "Registration added a grant to an unrelated demo source.")
    return grant, grant_receipt.pk


def verify_chat(org):
    from django.contrib.auth import get_user_model
    from django.test import Client
    from django.urls import reverse

    from apps.assistant import llm

    ready, _ = llm.is_available(org)
    if not ready:
        # Exercise the normal admin endpoint, including revision-checked persistence.
        client = Client()
        client.force_login(get_user_model().objects.get(email="dev-superuser@dev.local"))
        response = client.post(reverse("org-assistant-test", args=[org.slug]), HTTP_HOST="127.0.0.1")
        result = settings_reply(response, "AI settings connection test")
        require(not result.get("stale"), "AI settings changed while the connection test was running.")
        ready, reason = llm.is_available(org)
        safe_reasons = {
            "Could not reach the model provider.",
            "The endpoint or model does not support this request.",
            "The connection test deadline expired.",
            "The model did not call the synthetic chat tool.",
            "The model did not stream a chat answer after the tool result.",
            "The model did not complete the synthetic tool roundtrip.",
            "The provider is temporarily unavailable.",
            "The provider returned an invalid response.",
        }
        detail = reason if reason in safe_reasons else "Check the AI settings capability status."
        require(ready, f"The local model did not pass the Chat connection test. {detail}")


def configure(args, password):
    require(
        os.environ.get("TRELLUM_VERTICA_CHAT_FIXTURE") == PROJECT
        and os.environ.get("DJANGO_SETTINGS_MODULE") == DEV_SETTINGS,
        "Run fixture registration through the dedicated Docker host wrapper.",
    )
    import django
    from django.conf import settings
    from django.db import connection, transaction

    django.setup()
    require(
        settings.DEBUG and settings.DATA_DIR == Path("/data") and connection.vendor == "postgresql"
        and connection.settings_dict["HOST"] == "db"
        and connection.settings_dict["NAME"] == "trellum_portal",
        "Fixture registration requires the ordinary development demo database.",
    )
    from apps.accounts.dev import _persona_user
    from apps.accounts.models import User
    from apps.assistant.source_models import SourceReadGrant
    from apps.core import roles
    from apps.datasources.models import DataSource
    from apps.orgs.forms import AssistantConfigForm
    from apps.orgs.models import Organization, OrgAssistantConfig, OrgMembership
    from apps.studios.models import Studio

    provider = dict(enabled=True, provider=args.provider, auth_mode="none", openai_api="chat_completions",
                    model=args.model, base_url=MODEL_URL, api_key="", cloud_config={}, cloud_credentials={},
                    share_report_source=False, actions_enabled=False, monthly_budget_usd=None,
                    per_user_budget_usd=None, price_in_per_mtok=None, price_out_per_mtok=None)
    source = dict(type="vertica", description=DESCRIPTION, ai_discoverable=True,
                  config={"host": "catalog-warehouse", "port": 5433, "database": "trellumqa", "tls_mode": "disable"},
                  credentials={"user": "qa_reader", "password": password})
    emails = {"dev-superuser@dev.local", "dev-developer-demo-demo@dev.local"}
    with transaction.atomic():
        # Serialize first-time registration even when the demo has no org yet.
        with connection.cursor() as cursor:
            cursor.execute("SELECT host(inet_server_addr())")
            require(cursor.fetchone()[0] == os.environ.get("TRELLUM_VERTICA_CHAT_DB_IP"),
                    "The database connection does not terminate in the catalog QA database container.")
            cursor.execute("SELECT pg_advisory_xact_lock(%s, 0)", [0x56435141])
        require(
            not Organization.objects.exclude(slug="demo", name="Demo").exists()
            and not Studio.objects.exclude(org__slug="demo", slug="demo", name="Demo").exists(),
            "Fixture registration requires a disposable Demo workspace.",
        )
        org, _ = Organization.objects.get_or_create(slug="demo", defaults={"name": "Demo"})
        studio, _ = Studio.objects.get_or_create(org=org, slug="demo", defaults={"name": "Demo"})
        saved_provider = OrgAssistantConfig.objects.filter(org=org).first()
        saved_source = DataSource.objects.filter(studio=studio, name=SOURCE).first()
        grants = SourceReadGrant.objects.filter(studio=studio)
        demo_sources = DataSource.objects.filter(studio=studio, name__in=("demo_db", "ua_budget"))
        expected_sources = {("demo_db", "sqlite"), ("ua_budget", "file")}
        allowed_source_ids = set(demo_sources.values_list("pk", flat=True))
        if saved_source:
            allowed_source_ids.add(saved_source.pk)
        require(
            not DataSource.objects.exclude(pk__in=allowed_source_ids).exists()
            and set(demo_sources.values_list("name", "type")) <= expected_sources
            and not grants.exclude(datasource=saved_source).exists(),
            "Unexpected sources or grants in the dedicated demo. Use a fresh demo.",
        )
        if saved_provider or saved_source:
            require(
                saved_provider is not None and saved_source is not None
                and all(getattr(saved_provider, key) == value for key, value in provider.items())
                and all(getattr(saved_source, key) == value for key, value in source.items()
                        if key not in {"description", "ai_discoverable"})
                and saved_source.description in {DESCRIPTION, LEGACY_DESCRIPTION},
                "Existing provider or source differs from the requested fixture. Use a fresh demo.",
            )
            datasource = saved_source
            grant = grants.filter(datasource=datasource).first()
            require(grant is not None, "Existing warehouse fixture is missing its grant. Use a fresh demo.")
            admin = User.objects.get(email="dev-superuser@dev.local")
            developer = User.objects.get(email="dev-developer-demo-demo@dev.local")
            viewer = User.objects.get(email="dev-viewer-demo-demo@dev.local")
        else:
            require(
                not User.objects.exclude(email__in=emails | {"demo@trellum.local", "dev-viewer-demo-demo@dev.local"}).exists(),
                "Initial registration requires a fresh demo with only standard demo users.",
            )
            form = AssistantConfigForm(org=org, data=provider)
            if not form.is_valid():
                invalid = sorted(set(provider).intersection(form.errors))
                raise SystemExit(f"Local model settings failed validation in {', '.join(invalid) or 'the provider form'}.")
            form.save()
            datasource = DataSource.objects.create(studio=studio, name=SOURCE, **source)
            admin = _persona_user("superuser")
            OrgMembership.objects.get_or_create(org=org, user=admin, defaults={"role": roles.ORG_ADMIN})
            developer = _persona_user("developer:demo/demo")
            viewer = _persona_user("viewer:demo/demo")
            grant = None
        grant, audit_id = configure_source_grant(studio, datasource, grant, admin, developer, viewer)
        if datasource.description == LEGACY_DESCRIPTION:
            datasource.description = DESCRIPTION
            datasource.save(update_fields=["description"])
        studio.ensure_dirs()
    verify_chat(org)
    print(f"Retail Vertica fixture ready. source_id={grant.pk}; settings audit_id={audit_id}; viewer access is ungranted.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="qwen3.5:9b")
    parser.add_argument("--provider", choices=("custom", "litellm"), default="litellm")
    parser.add_argument("--inside-demo", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", args.model),
            "Use the operator's local model ID.")
    raw = sys.stdin.buffer.read(8193)
    require(len(raw) <= 8192, "Reader connection JSON is too large.")
    password = reader_password(raw)
    try:
        if args.inside_demo:
            configure(args, password)
        else:
            return host_setup(args, raw)
    except Exception as exc:
        # Never print a DB exception or traceback that could include credentials.
        raise SystemExit(f"Demo fixture registration failed ({type(exc).__name__}).") from None


if __name__ == "__main__":
    sys.exit(main())
