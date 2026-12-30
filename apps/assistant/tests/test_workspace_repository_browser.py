"""Repository setup guidance is an action in Chat and does not submit work."""
import pytest
from playwright.sync_api import expect

from apps.assistant import private_runtime, work
from apps.assistant.models import PrivateWork, PublicationOperation
from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant.tests.test_conversation_tree_browser import capture, prepare_reports
from apps.assistant.tests.test_inline_charts_browser import _sample_charts
from apps.assistant.tests.test_workspace_browser import (  # noqa: F401
    author_workspace_browser, fast_renderer, installed_package, trusted_install, workspace_browser,
)
from apps.core import roles
from apps.orgs.models import OrgAssistantConfig
from apps.studios.models import StudioMembership, StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)


def test_repository_setup_from_open_work_keeps_tab_and_draft(author_workspace_browser, fast_renderer):
    page, base, old, turns, errors = author_workspace_browser
    context, one, _ = prepare_reports(old)
    analysis, _ = work.create_work(files=[
        {"path": "reports/finding/report.yaml", "content": "kind: analysis\nslug: finding\nname: Finding\n"},
        {"path": "reports/finding/content.md", "content": "## Synthetic analysis"},
    ], **context)
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role=roles.ADMIN)
    StudioRepo.objects.filter(studio=old.studio).delete()
    report_url = base + f"/chat?conversation={old.pk}&work={one[0].pk}"
    page.goto(report_url)
    dialog = page.locator("#chatRepositoryDialog")
    keep = page.locator("#privateReportKeep")
    publish = page.locator("#publicationReviewOpen")
    expect(publish).to_have_text("Publish report")
    writes = []
    page.on("request", lambda request: writes.append(request.url) if request.method == "POST" else None)

    keep.click()
    expect(dialog).to_contain_text("Connect a repository to keep this version")
    dialog.get_by_role("button", name="Maybe later").click()
    expect(keep).to_be_focused()

    page.locator("#privateReportChat").click()
    composer = page.locator("#assistantInput")
    composer.fill("Continue this report later")
    page.locator("#privateOverlayClose").click()

    publish.click()
    expect(dialog).to_contain_text("Connect a repository to publish this report")
    capture(page, "repository-report-publish-desktop.png")
    with page.expect_popup() as popup:
        dialog.get_by_role("link", name="Connect repository").click()
    setup = popup.value
    expect(setup.get_by_role("heading", name="Do you have a repository ready?")).to_be_visible()
    expect(setup.get_by_role("button", name="Yes", exact=False)).to_be_visible()
    expect(setup.get_by_role("button", name="No", exact=False)).to_be_visible()
    capture(setup, "repository-from-chat-desktop.png")

    # Simulate the repository worker completing verification. No Git service
    # or paid provider participates and returning must not repeat Publish.
    ready_repo(old.studio)
    with setup.expect_event("close"):
        setup.get_by_role("button", name="Back to Chat").click()
    page.bring_to_front()
    # Headless Playwright does not always focus the remaining browser tab.
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(publish).to_have_text("Review publication")
    expect(dialog).to_be_hidden()
    assert page.url == report_url
    assert writes == [] and turns == []
    assert PrivateWork.objects.get(pk=one[0].pk).kept_revision_id is None
    assert not PublicationOperation.objects.exists()

    page.locator("#privateReportChat").click()
    expect(composer).to_have_value("Continue this report later")
    page.locator("#privateOverlayClose").click()
    with page.expect_response(lambda response: response.url.endswith("/keep")) as result:
        keep.click()
    assert result.value.ok
    expect(keep).to_have_text("Kept this version")

    # The Work menu and the open analysis use the same permission gate.
    StudioRepo.objects.filter(studio=old.studio).update(verified_sha="")
    page.goto(base + f"/chat?conversation={old.pk}")
    row = page.locator(f'#privateWorkList li[data-work="{analysis.pk}"]')
    row.locator("summary").click()
    row.get_by_role("button", name="Publish analysis").click()
    expect(dialog).to_contain_text("Finish repository setup to publish this analysis")
    expect(dialog.get_by_role("link", name="Finish repository setup")).to_be_visible()
    page.keyboard.press("Escape")
    row.locator(".assistant-work-open").click()
    publish.click()
    expect(dialog).to_contain_text("Finish repository setup to publish this analysis")
    assert len(writes) == 1 and not PublicationOperation.objects.exists()
    assert errors == []


def test_incomplete_repository_explains_answer_actions_for_developer_only(
    author_workspace_browser, monkeypatch,
):
    page, base, old, turns, errors = author_workspace_browser
    OrgAssistantConfig.objects.filter(org=old.org).update(actions_enabled=True)
    StudioRepo.objects.filter(studio=old.studio).update(verified_sha="")
    monkeypatch.setattr(private_runtime, "get_runtime", lambda: object())
    old.state["transcript"] = [
        {"role": "user", "content": "Compare regions"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "| Region | Revenue |\n| --- | --- |\n| North | 42 |"}
        ], "charts": _sample_charts()[:1]},
    ]
    old.save(update_fields=["state"])
    url = base + f"/chat?conversation={old.pk}"
    page.goto(url)
    expect(page.get_by_role("button", name="Repository required")).to_be_visible()
    writes = []
    page.on("request", lambda request: writes.append(request.url) if request.method == "POST" else None)

    dialog = page.locator("#chatRepositoryDialog")
    for action, phrase in (
        ("Draft report from this answer", "draft a report"),
        ("Build full report", "build a report"),
    ):
        page.get_by_role("button", name=action, exact=True).click()
        expect(dialog).to_contain_text(f"Finish repository setup to {phrase}")
        expect(dialog).to_contain_text("Ask a studio administrator to finish setting up the repository.")
        expect(dialog.locator("a[href]")).to_have_count(0)
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()

    assert writes == [] and turns == []
    assert not PrivateWork.objects.exists()
    composer = page.locator("#assistantInput")
    composer.fill("Preserve earlier text")
    ready_repo(old.studio)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_role("button", name="Repository required")).to_be_hidden()
    expect(composer).to_have_value("Preserve earlier text")
    page.get_by_role("button", name="Draft report from this answer").click()
    expect(composer).to_have_value(
        "Build a new private report from the answer I replied to. "
        "Use the same data, period, filters and units. Include key metrics, a labeled chart "
        "and a supporting table. Identify missing data. Build the preview and keep it private."
        "\n\nPreserve earlier text"
    )
    assert writes == [] and turns == []
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role=roles.VIEWER)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_role("button", name="Repository required")).to_be_hidden()
    expect(page.get_by_role("button", name="Draft report from this answer")).to_be_hidden()
    expect(page.get_by_role("button", name="Build full report")).to_be_hidden()
    assert errors == []
