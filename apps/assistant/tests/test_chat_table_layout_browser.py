"""Wide answer tables scroll inside the authoring composer instead of crushing cells."""
import pytest
from playwright.sync_api import expect

from apps.assistant.tests.test_workspace_browser import author_workspace_browser, workspace_browser, ensure_work_overview  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import fast_renderer, installed_package, trusted_install  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
from apps.assistant.tests.test_private_preview_browser import open_prepared


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_authoring_answer_table_remains_readable_and_composer_usable(author_workspace_browser, fast_renderer, tmp_path):
    page, base, chat, turns, errors = author_workspace_browser
    table = (
        '| Order date | Region | Net sales (USD) | Daily total (USD) | Rows with missing sales or region |\n'
        '| --- | --- | --- | --- | --- |\n'
        '| 2026-11-27 | East | 2194.25 | 7168.10 | 0 |\n'
        '| 2026-11-27 | West | 1771.26 | 7168.10 | 0 |\n'
    )
    chat.state = {'transcript': [{'role': 'assistant', 'content': table}]}
    chat.save(update_fields=['state'])
    item = synthetic_candidate({'studio': chat.studio, 'actor': chat.user, 'session': chat})
    page.goto(base + f'/chat?conversation={chat.pk}')
    open_prepared(page, item)
    page.locator('#privateReportChat').click()
    for width in (1440, 390):
        page.set_viewport_size({'width': width, 'height': 1000})
        ensure_work_overview(page, opened=False)
        wrap = page.locator('#assistantMessages .assistant-md-table')
        expect(wrap).to_be_visible()
        date = wrap.locator('tbody td').first
        expect(date).to_have_text('2026-11-27')
        sizes = date.evaluate('''cell => {
            const wrap = cell.closest('.assistant-md-table');
            const box = cell.getBoundingClientRect();
            return {height: box.height, width: box.width, scroll: wrap.scrollWidth,
                available: wrap.clientWidth, panel: document.querySelector('#assistantPanel').clientWidth};
        }''')
        page.screenshot(path=str(tmp_path / f'answer-table-{width}.png'))
        assert sizes['height'] < 60 and sizes['width'] > 70
        assert sizes['scroll'] > sizes['available'] > 200
        assert sizes['available'] <= sizes['panel']
        wrap.evaluate('(node) => { node.scrollLeft = node.scrollWidth; }')
        expect(wrap.locator('th').last).to_have_text('Rows with missing sales or region')
        page.locator('#assistantInput').fill('A new question')
        expect(page.locator('#assistantSend')).to_be_enabled()
        expect(page.locator('#assistantSend')).to_have_text('Send')
        page.screenshot(path=str(tmp_path / f'answer-table-{width}.png'))
        page.locator('#assistantInput').fill('')
    assert turns == [] and errors == []
