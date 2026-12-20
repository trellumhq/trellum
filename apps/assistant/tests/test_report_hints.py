import os
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import report_calculations, source_tools
from apps.assistant.models import AssistantSession
from apps.assistant.report_hints import report_hints
from apps.assistant.repository_context import encoded
from apps.assistant.tests.test_private_work import ctx  # noqa: F401
from apps.assistant.tools import AssistantToolbox
from apps.reports.models import Report, SourceQuarantine
from apps.reports.native_models import NativeReportArtifact

REVENUE_SQL = '''REVENUE_BY_DAY = """
SELECT business_day, SUM(gross_bookings - refunds) AS net_revenue
FROM finance.bookings
WHERE payment_status = 'settled'
  AND is_test IS FALSE
GROUP BY business_day
"""
RETENTION = """
SELECT AVG(retention_days) FROM product.cohorts
"""
'''


@pytest.fixture
def toolbox(ctx, assistant_config):
    box = AssistantToolbox(**ctx)
    box.workspace_source_first = True
    return box


@pytest.fixture
def daily_kpi(studio_tree, write_report):
    row = Report.objects.create(studio=studio_tree, slug="daily-kpi", name="Daily KPI")
    directory = write_report(row.slug, name=row.name)
    (directory / "queries.py").write_text(REVENUE_SQL)
    return row, directory


def quarantine(report, *, slug):
    return SourceQuarantine.objects.create(
        studio_identity=report.studio_id, slug=slug, source_path=f"reports/{report.slug}",
        repository_identity="held-repo", configuration_generation=1, attempt_identity=uuid4(),
    )


@pytest.mark.django_db
def test_report_hints_rank_matches_and_pin_metadata(toolbox):
    winner = Report.objects.create(studio=toolbox.studio, slug="revenue-retention", name="Revenue Retention")
    Report.objects.create(studio=toolbox.studio, slug="growth", name="Quarterly Revenue")
    Report.objects.create(studio=toolbox.studio, slug="how-are-the", name="How And The")
    Report.objects.create(studio=toolbox.studio, slug="retentionist", name="Other")
    Report.objects.create(studio=toolbox.studio, slug="old-revenue", name="Old Revenue", present_in_scan=False)
    held = Report.objects.create(studio=toolbox.studio, slug="held-revenue", name="Held Revenue")
    SourceQuarantine.objects.create(
        studio_identity=toolbox.studio.pk, slug=held.slug, source_path=f"reports/{held.slug}",
        repository_identity="held-repo", configuration_generation=1,
        attempt_identity="d77568cb-d63a-4aeb-844b-d8f976c50824",
    )

    hints = report_hints(toolbox, "How are revenue and retention trending?")
    assert [hint["slug"] for hint in hints] == ["revenue-retention", "growth"]
    assert hints[0] == {
        "title": winner.name,
        "slug": winner.slug,
        "paths": ["reports/revenue-retention/report.yaml", "reports/revenue-retention/queries.py"],
    }
    assert f"report-source:{winner.pk}" in {pin["id"] for pin in toolbox.session.authoring_context["pins"]}
    assert report_hints(toolbox, "How are they and what can you show?") == []


@pytest.mark.django_db
def test_relevant_report_calculation_without_matching_title(toolbox, daily_kpi, write_report, tmp_path):
    row, directory = daily_kpi
    title_match = Report.objects.create(studio=toolbox.studio, slug="revenue-index", name="Revenue Index")
    write_report(title_match.slug, name=title_match.name)
    marker = tmp_path / "report-code-ran"
    (directory / "queries.py").write_text(
        REVENUE_SQL
        + """
PRIVATE_REVENUE = \"\"\"
SELECT SUM(net_revenue) FROM finance.bookings WHERE db_password = 'EXAMPLE_SECRET_LITERAL'
\"\"\"
"""
        + f"\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    (directory / "generator.py").write_text(
        "def calculate(daily):\n"
        "    daily['revenue_per_payer'] = daily['net_revenue'] / daily['payers']\n"
    )

    hints = report_hints(toolbox, "How is revenue today?")
    assert [hint["slug"] for hint in hints][:1] == [row.slug]
    calculations = hints[0]["calculations"]
    query = next(c for c in calculations if c["path"] == "reports/daily-kpi/queries.py")
    assert 1 <= query["line"] <= 2
    for text in ("SUM(gross_bookings - refunds)", "finance.bookings", "payment_status = 'settled'",
                 "is_test IS FALSE"):
        assert text in query["text"]
    generator = next(c for c in calculations if c["path"] == "reports/daily-kpi/generator.py")
    assert generator["line"] == 2
    assert "daily['net_revenue'] / daily['payers']" in generator["text"]
    assert "retention_days" not in repr(calculations)
    assert "EXAMPLE_SECRET_LITERAL" not in repr(calculations)
    assert "db_password" not in repr(calculations)
    assert "report-code-ran" not in repr(calculations)
    assert not marker.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("bad_source", [
    "symlink", "directory_symlink", "fifo", "binary", "large", "python_syntax", "yaml_syntax", "wrong_slug",
])
def test_report_hints_refuse_unsafe_source(toolbox, daily_kpi, tmp_path, bad_source):
    _, directory = daily_kpi
    path = directory / "queries.py"
    if bad_source == "directory_symlink":
        outside = tmp_path / "outside-report"
        directory.rename(outside)
        directory.symlink_to(outside, target_is_directory=True)
    elif bad_source in ("fifo", "symlink"):
        path.unlink()
        if bad_source == "fifo":
            os.mkfifo(path)
        else:
            target = tmp_path / "outside-queries.py"
            target.write_text(REVENUE_SQL)
            path.symlink_to(target)
    elif bad_source == "binary":
        path.write_bytes(b"\x00" + REVENUE_SQL.encode())
    elif bad_source == "large":
        path.write_text(REVENUE_SQL + "#" + "x" * (1024 * 1024))
    elif bad_source == "python_syntax":
        path.write_text(REVENUE_SQL + "\ndef missing_body():\n")
    elif bad_source == "yaml_syntax":
        (directory / "report.yaml").write_text("slug: [\n")
    else:
        (directory / "report.yaml").write_text("slug: another-report\nname: Daily KPI\n")

    assert report_hints(toolbox, "How is revenue today?") == []
    assert toolbox.session.authoring_context is None


@pytest.mark.django_db
@pytest.mark.parametrize("changes", [
    {"attached_source_id": 1},
    {"context_refs": [{"kind": "source"}]},
    {"share_report_source": False},
    {"scope": "report"},
    {"workspace_source_first": False},
])
def test_report_hints_skip_ineligible_turns(toolbox, daily_kpi, changes):
    for key, value in changes.items():
        setattr(toolbox, key, value)
    assert report_hints(toolbox, "What is revenue?") == []


@pytest.mark.django_db
def test_report_hints_recheck_organization_policy_and_actor(toolbox, daily_kpi, assistant_config):
    assistant_config.share_report_source = False
    assistant_config.save(update_fields=["share_report_source"])
    assert report_hints(toolbox, "What is revenue?") == []

    assistant_config.share_report_source = True
    assistant_config.save(update_fields=["share_report_source"])
    toolbox.actor.__class__.objects.filter(pk=toolbox.actor.pk).update(is_active=False)
    toolbox._executing_prechecked = True
    assert report_hints(toolbox, "What is revenue?") == []
    assert toolbox.session.authoring_context is None


@pytest.mark.django_db
@pytest.mark.parametrize("revoke", ["sharing", "report_removed", "report_quarantined"])
def test_calculation_history_uses_report_source_pin(toolbox, daily_kpi, assistant_config, revoke):
    row, _ = daily_kpi
    assert report_hints(toolbox, "What is revenue?")[0]["calculations"]
    session = toolbox.session
    session.refresh_from_db()
    assert f"report-source:{row.pk}" in {pin["id"] for pin in session.authoring_context["pins"]}
    assert "gross_bookings" not in repr((session.authoring_context, session.state, session.transcript))
    source_tools.check_history(session, actor=toolbox.actor, studio=toolbox.studio)

    if revoke == "sharing":
        assistant_config.share_report_source = False
        assistant_config.save(update_fields=["share_report_source"])
    elif revoke == "report_removed":
        row.present_in_scan = False
        row.save(update_fields=["present_in_scan"])
    else:
        quarantine(row, slug="former-kpi-slug")
    with pytest.raises(PermissionDenied):
        source_tools.check_history(session, actor=toolbox.actor, studio=toolbox.studio)


@pytest.mark.django_db
def test_report_hints_do_not_read_quarantined_source_path(toolbox, daily_kpi):
    row, _ = daily_kpi
    quarantine(row, slug="former-kpi-slug")

    assert report_hints(toolbox, "What is revenue?") == []
    assert toolbox.session.authoring_context is None


@pytest.mark.django_db
def test_report_hints_do_not_disclose_to_selected_report_viewer(toolbox, daily_kpi, selected_viewer):
    session = AssistantSession.objects.create(
        studio=toolbox.studio, org=toolbox.studio.org, user=selected_viewer, purpose="workspace",
    )
    restricted = AssistantToolbox(toolbox.studio, actor=selected_viewer, session=session)
    restricted.workspace_source_first = True
    assert report_hints(restricted, "What is revenue?") == []
    assert session.authoring_context is None


@pytest.mark.django_db
def test_report_hints_exclude_unavailable_rows_and_limit_results(toolbox, settings):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = False
    Report.objects.create(
        studio=toolbox.studio, slug="a-revenue", audience=Report.AUDIENCE_PRIVATE,
    )
    Report.objects.create(
        studio=toolbox.studio, slug="b-revenue", archived_in_scan=True,
    )
    Report.objects.create(studio=toolbox.studio, slug="../c-revenue")
    frozen = Report.objects.create(studio=toolbox.studio, slug="d-revenue")
    NativeReportArtifact.objects.create(report=frozen, receipt_identity=uuid4(), byte_count=0)
    for number in range(10):
        Report.objects.create(studio=toolbox.studio, slug=f"revenue-{number}")

    assert [hint["slug"] for hint in report_hints(toolbox, "What is revenue?")] == [
        "revenue-0", "revenue-1", "revenue-2", "revenue-3",
    ]


@pytest.mark.django_db
def test_calculation_evidence_stays_within_report_and_byte_bounds(toolbox, write_report):
    markets = ", ".join(f"'market-{number:03d}-é'" for number in range(75))
    query = f'''{{name}} = """
SELECT SUM(net_revenue) FROM finance.bookings
WHERE region IN ({markets})
"""
'''
    for number in range(6):
        row = Report.objects.create(studio=toolbox.studio, slug=f"kpi-{number}", name=f"KPI {number}")
        directory = write_report(row.slug, name=row.name)
        (directory / "queries.py").write_text(
            query.format(name="DAILY_REVENUE") + query.format(name="WEEKLY_REVENUE")
        )
    hints = report_hints(toolbox, "What is revenue?")
    assert len(hints) == 4
    assert hints[0]["calculations"]
    assert len(encoded(hints)) <= 8192
    for hint in hints:
        for item in hint.get("calculations", []):
            assert "'market-074-é')" in item["text"]


@pytest.mark.django_db
def test_report_calculation_candidate_reads_are_bounded(toolbox, write_report, monkeypatch):
    seen = []
    manifest = report_calculations.manifest

    def record_manifest(fd, slug):
        seen.append(slug)
        return manifest(fd, slug)

    monkeypatch.setattr(report_calculations, "manifest", record_manifest)
    for number in range(30):
        slug = f"kpi-{number:02d}"
        Report.objects.create(studio=toolbox.studio, slug=slug, name="KPI")
        directory = write_report(slug)
        (directory / "queries.py").write_text(REVENUE_SQL)

    assert report_hints(toolbox, "What is revenue?")
    assert len(seen) == 25
