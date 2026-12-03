# ruff: noqa: F811
"""Legacy-history trusted native validation wording with synthetic controller/renderer seams."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from django.db import connections
from playwright.sync_api import expect

from apps.assistant import private_preview, work
from apps.assistant.disclosure_models import PublicationDisclosureIntent
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    trusted_install,
)
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.test_build_evidence import (  # noqa: F401
    action_authority,
    executed,
)
from apps.assistant.tests.test_publication_admission import make_review
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_workspace_browser import open_publication_review, ensure_work_overview, workspace_browser  # noqa: F401
from apps.studios.models import StudioMembership, StudioRepo
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_exact_native_validation_label_and_consent(workspace_browser, backend, fast_renderer, mobile, tmp_path):
    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    ctx = {'studio': old.studio, 'actor': old.user, 'session': old}
    backend[1].output = export_preview(synthetic_context())
    def run_controller():
        try:
            return executed(ctx, backend)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        source, revision, candidate = pool.submit(run_controller).result(timeout=15)
    repo = StudioRepo.objects.create(studio=old.studio, repo_url='https://github.com/owner/repository.git', auth_method='none')
    preparation = private_preview.admit(candidate, idempotency_key='browser-native', **ctx)
    assert private_preview.run_once()
    native = ctx, source, revision, candidate, repo, preparation
    row = make_review(native, confirm=True)
    if mobile:
        page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#assistantInput').fill('Private draft remains in Chat')
    ensure_work_overview(page)
    item = page.locator(f'#privateWorkList li[data-work="{source.pk}"]')
    open_publication_review(page, item)
    # Exact-file history never grants combined save-and-activate approval.
    assert not PublicationDisclosureIntent.objects.exists()
    expect(page.locator('#publicationFiles li')).to_have_count(3)
    expect(page.locator('#publicationEvidence')).to_contain_text('Native preview with selected source only')
    expect(page.locator('#publicationEvidence')).to_contain_text('Native output validated')
    # Historical confirmation is recovered; new work uses compact disclosure.
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    artifacts = Path(os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path))
    artifacts.mkdir(parents=True, exist_ok=True)
    size = '390x844' if mobile else '1600x900'
    page.locator('#publicationEvidence').scroll_into_view_if_needed()
    page.screenshot(path=str(artifacts / f'native-validation-{size}.png'))
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    assert row.disclosure_confirmation.binding
    private_preview.cancel(preparation.pk, **ctx)
    page.locator('#publicationClose').click()
    open_publication_review(page, item)
    # The old confirmation is no longer valid. Reopening returns to automatic
    # compact checks rather than reusing historical exact-file authority.
    expect(page.locator('#publicationReview')).to_be_hidden()
    expect(page.locator('#compactPublication')).to_be_visible()
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report')
    expect(page.locator('#compactPublish')).to_be_disabled()
    from apps.assistant import source_review
    assert source_review.read_review(row, **ctx)['status'] == 'stale'
    page.screenshot(path=str(artifacts / f'native-validation-stale-{size}.png'))
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    ensure_work_overview(page)
    page.locator('#privateChatView').click()
    expect(page.locator('#assistantInput')).to_have_value('Private draft remains in Chat')
    assert work.PrivateWork.objects.filter(pk=source.pk).exists()
    assert turns == [] and errors == []
