"""Draft ownership around authorized report lookups and cached page restoration."""
import pytest
from playwright.sync_api import expect

from apps.assistant import context_refs
from apps.assistant.tests.test_workspace_browser import (  # noqa: F401
    author_workspace_browser, workspace_browser, fast_renderer, installed_package, trusted_install,
)
from apps.assistant.tests.test_workspace_report_context_browser import prepare_source_reports

pytestmark = pytest.mark.django_db(transaction=True)


def expose_assistant(page):
    page.add_init_script("""(() => {
        let mount;
        Object.defineProperty(window, 'TrellumAssistantWorkspace', {
            configurable: true, get: () => mount,
            set: factory => { mount = assistant => {
                window.__releaseAssistant = assistant;
                return factory(assistant);
            }; }
        });
    })();""")


def test_availability_change_during_report_lookup_preserves_draft(author_workspace_browser, fast_renderer):
    page, base, chat, turns, errors = author_workspace_browser
    _, (report,) = prepare_source_reports(chat, 'Revenue report')
    expose_assistant(page)
    page.goto(base + f'/chat?conversation={chat.pk}&work={report[0].pk}')
    expect(page.frame_locator('#privateReportFrame iframe').locator('canvas').first).to_be_visible()
    page.locator('#privateReportChat').click()
    draft = page.locator('#assistantInput')
    draft.fill('Explain this report')
    held, posts = [], []
    page.route('**/assistant/context?*', lambda route: held.append(route), times=1)
    page.on('request', lambda request: posts.append(request) if request.url.endswith('/message') else None)
    with page.expect_request('**/assistant/context?*'):
        page.locator('#assistantSend').click()
    page.evaluate('window.__releaseAssistant.configure({available: false})')
    held.pop().continue_()
    page.wait_for_function('!window.__releaseAssistant.occupied()')
    expect(draft).to_have_value('Explain this report')
    expect(page.locator('#assistantSend')).to_be_disabled()
    assert posts == [] and turns == [] and errors == []


@pytest.mark.parametrize("role_fixture", ["workspace_browser", "author_workspace_browser"], ids=["viewer", "developer"])
def test_cached_page_restore_disables_composer_until_saved_draft_is_restored(request, role_fixture, report_row):
    page, base, chat, turns, errors = request.getfixturevalue(role_fixture)
    expose_assistant(page)
    page.goto(base + f'/chat?conversation={chat.pk}')
    expect(page.locator('#assistantInput')).to_be_enabled()
    choice, = context_refs.choices(kind='report', query=report_row.slug,
                                   studio=chat.studio, actor=chat.user, session=chat)['results']
    ref = {key: choice[key] for key in ('kind', 'id', 'revision')}
    page.evaluate('ref => window.__releaseAssistant.refs([ref])', ref)
    draft = page.locator('#assistantInput')
    draft.fill('My saved draft')
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
    held = []
    url = base + f'/api/assistant/sessions/{chat.pk}'
    page.route(url, lambda route: held.append(route), times=1)
    with page.expect_request(url):
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    # Native disabled state prevents the proposed typing race during revalidation.
    expect(draft).to_be_disabled()
    expect(page.locator('#assistantAddContext')).to_be_disabled()
    if role_fixture == 'author_workspace_browser':
        expect(page.locator('#assistantAttachEvidence')).to_be_disabled()
    else:
        expect(page.locator('#assistantAttachEvidence')).to_have_count(0)
    held.pop().continue_()
    expect(draft).to_be_enabled()
    expect(page.locator('#assistantAddContext')).to_be_enabled()
    expect(draft).to_have_value('My saved draft')
    expect(page.locator('#assistantContextChips button')).to_have_count(1)
    assert page.evaluate('window.__releaseAssistant.refs()') == [ref]
    assert turns == [] and errors == []
