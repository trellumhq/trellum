"""Organization selection and current studio roles on the existing portal routes."""
import pytest
from django.test import Client
from django.urls import reverse

from apps.assistant.models import AssistantSession
from apps.core import roles
from apps.core.models import AuditLog
from apps.orgs.models import OrgMembership
from apps.reports.models import Report
from apps.runner.models import Run

pytestmark = pytest.mark.django_db


def _studio_url(studio):
    return f"/s/{studio.org.slug}/{studio.slug}"


def _report(studio, slug, label):
    report = Report.objects.create(studio=studio, slug=slug, name=label)
    output = studio.output_dir / slug
    output.mkdir(parents=True)
    (output / "index.html").write_text(f"<html><head></head><body>{label}</body></html>")
    (output / "report.csv").write_text(f"label\n{label}\n")
    return report


def test_switch_organizations_and_revoke_studio_role_in_an_open_session(
    org_admin, member, make_user, org, other_org, studio, studio2, other_studio,
    grant_studio, client, settings,
):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    developer = make_user("developer@demo.example", org=org)
    viewer = make_user("viewer@rival.example", org=other_org)
    OrgMembership.objects.create(user=member, org=other_org)
    grant_studio(member, studio, roles.DEVELOPER)
    grant_studio(member, other_studio, roles.VIEWER)
    grant_studio(developer, studio, roles.DEVELOPER)
    grant_studio(viewer, other_studio, roles.VIEWER)

    left = _report(studio, "summary", "Left summary")
    right = _report(other_studio, "summary", "Right summary")
    _report(studio2, "summary", "Restricted summary")
    left_base, right_base = _studio_url(studio), _studio_url(other_studio)
    hidden_base = _studio_url(studio2)
    chat = AssistantSession.objects.create(
        studio=studio, org=org, user=member, purpose="workspace", title="Left conversation",
    )
    chat_url = f"/api/assistant/sessions/{chat.pk}?purpose=workspace"
    run_url = "/api/reports/summary/run"
    history_url = "/api/reports/summary/status"
    report_url = "/r/summary/index.html"
    export_url = "/r/summary/report.csv"

    def cards(response):
        return [card["studio"] for card in response.context["cards"]]

    client.force_login(member)
    assert cards(client.get("/", {"org": org.slug})) == [studio]
    assert cards(client.get("/", {"org": other_org.slug})) == [other_studio]
    assert client.session["active_org"] == other_org.slug
    assert cards(client.get("/")) == [other_studio]
    assert client.get(left_base + report_url).status_code == 200
    assert client.get(right_base + report_url).status_code == 200
    assert client.get(hidden_base + report_url).status_code == 404

    for base, label in ((left_base, left.name), (right_base, right.name)):
        registry = client.get(base + "/api/registry").json()
        assert [row["name"] for row in registry["reports"]] == [label]
        lookup = client.get(base + "/api/jump", {"q": label})
        assert [row["label"] for row in lookup.json()["results"]] == [label]
        assert lookup["Cache-Control"] == "private, no-store"
    assert client.get(right_base + "/api/jump", {"q": left.name}).json()["results"] == []
    assert client.get(hidden_base + "/api/registry").status_code == 404
    assert client.get(hidden_base + "/api/jump", {"q": "summary"}).status_code == 404
    export = client.get(left_base + export_url)
    assert export.status_code == 200
    assert b"Left summary" in b"".join(export.streaming_content)
    assert client.get(hidden_base + export_url).status_code == 404
    assert client.get(left_base + chat_url).status_code == 200
    assert client.get(right_base + chat_url).status_code == 404

    assert client.post(left_base + run_url).json()["status"] == "queued"
    assert client.post(right_base + run_url).status_code == 403
    run = Run.objects.get(report=left, requested_by=member, status=Run.QUEUED)
    assert client.get(left_base + history_url).status_code == 200
    assert client.get(hidden_base + history_url).status_code == 404
    assert not Run.objects.filter(report=right).exists()

    admin_client = Client()
    admin_client.force_login(org_admin)
    revoke_url = reverse("org-member-studio-role", args=(org.slug, member.pk))
    assert admin_client.get(f"/orgs/{org.slug}/settings/members").status_code == 200
    assert admin_client.get(f"/orgs/{other_org.slug}/settings/members").status_code == 404
    assert admin_client.post(revoke_url, {"studio_id": studio.pk, "role": ""}).status_code == 302
    assert AuditLog.objects.filter(org=org, actor=org_admin, action="member.revoke_studio").count() == 1

    # These are fresh requests made by the original browser session after the role changed.
    for suffix in (report_url, export_url, history_url, chat_url, "/api/registry", "/api/jump"):
        assert client.get(left_base + suffix).status_code == 404, suffix
    assert client.post(left_base + run_url).status_code == 404
    assert client.get(right_base + report_url).status_code == 200
    assert cards(client.get("/", {"org": org.slug})) == []
    assert cards(client.get("/", {"org": other_org.slug})) == [other_studio]

    assert cards(client.get("/", {"org": org.slug})) == []
    remove_url = reverse("org-member-remove", args=(org.slug, member.pk))
    assert admin_client.post(remove_url).status_code == 302
    assert cards(client.get("/")) == [other_studio]
    assert client.session["active_org"] == other_org.slug
    assert AuditLog.objects.filter(org=org, actor=org_admin, action="member.remove").count() == 1

    # The admitted studio run is retained. Current role controls subsequent requests.
    run.refresh_from_db()
    assert run.status == Run.QUEUED
    Run.objects.filter(pk=run.pk).update(status=Run.SUCCESS)
    client.force_login(developer)
    assert client.get(left_base + history_url).json()["history"][0]["status"] == Run.SUCCESS
    assert client.get(right_base + report_url).status_code == 404
    client.force_login(viewer)
    assert client.get(right_base + report_url).status_code == 200
    assert client.get(right_base + history_url).status_code == 403
    assert client.get(left_base + history_url).status_code == 404
    assert client.post(right_base + run_url).status_code == 403
