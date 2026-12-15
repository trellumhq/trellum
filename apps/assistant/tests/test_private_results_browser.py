"""New synthetic Chat journeys through real resume, typed reads and native pane.

Fake SDK HTTP supplies stopped guest output; the LLM adapter is deterministic.
The native renderer seam produces the actual interactive component document.
These are application tests, not production runtime qualification.
"""
from pathlib import Path
import json
import os
import uuid

from apps.assistant.tests.review_preparation_fixtures import automatic_reviews  # noqa: F401
import pytest
from playwright.sync_api import expect

from apps.assistant import llm, private_runs, private_preview, turns, work
from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_workspace_browser import workspace_browser  # noqa: F401
from apps.assistant.tests.test_private_authoring import make_box, create, FILES
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import installed_package, trusted_install, fast_renderer  # noqa: F401
from apps.assistant.tests.test_provider_runtime import response, tool
from trellum.analysis_results import export_analysis_result
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context

REAL_STREAM = llm.stream_turn
ARTIFACTS = Path(os.environ.get('TRELLUM_TEST_ARTIFACTS', '/tmp/trellum-private-result-browser'))
TABLES = [
    {'label': 'Regional observations', 'columns': ['Region', 'Orders'], 'rows': [['North', 42], ['South', None]]},
    {'label': 'Channel observations', 'columns': ['Channel', 'Share'], 'rows': [['Direct', 0.5], ['Partner', 0.25]]},
]


@pytest.fixture
def journey(workspace_browser, org_admin, login, assistant_config, monkeypatch, backend):
    page, base, old, _, errors = workspace_browser
    type(assistant_config).objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    client = login(org_admin)
    page.context.clear_cookies()
    page.context.add_cookies([{'name': name, 'value': c.value, 'url': base.split('/s/')[0]} for name, c in client.cookies.items()])
    monkeypatch.setattr(llm, 'stream_turn', REAL_STREAM)
    calls = []
    def adapter(config, messages, system, *args, **kwargs):
        calls.append((messages, system))
        marker = '<data source="exploratory-code-cells">'
        prompt = next((block['text'] for block in system if marker in block.get('text', '')), '')
        if prompt:
            from apps.assistant.tests.test_answer_review import submission
            observations = json.loads(prompt.split(marker, 1)[1].split('</data>', 1)[0])
            entries = [dict(role='tool', name='private_analysis_table', tool_use_id=o['tool_result_id'],
                provenance={**o['context'], 'columns': o['columns'], 'rows': o['rows']}) for o in observations]
            args = submission(entries[0])
            args['interpretation']['question'] = 'Read the requested regional and channel values as exploratory observations.'
            args['text'] = 'Returned observations: {{result}} and {{second}}.'
            from apps.assistant.answer_review import reference
            refs = [reference(entry) for entry in entries[:2]]
            args['intended'] = [{k: r[k] for k in ('tool_result_id', 'evidence_hash')} | {'context': {}} for r in refs]
            args['claims'] = []
            for index, (entry, ref) in enumerate(zip(entries[:2], refs)):
                prov = entry['provenance']
                column = next(i for i, v in enumerate(prov['rows'][0]) if type(v) in (int, float))
                args['claims'].append({**ref, 'id': 'result' if index == 0 else 'second', 'row': 0,
                    'column': prov['columns'][column], 'scope': 'cell', 'expected': prov['rows'][0][column]})
            for check in args['checks'].values():
                if check['state'] == 'assessed':
                    check['evidence'] = [{k: r[k] for k in ('tool_result_id', 'evidence_hash')} for r in refs]
        else:
            args = {'mode': 'help', 'text': 'The private report preparation is available below.'}
        yield response([tool(name='submit_answer', args=args)])
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    from apps.assistant import private_runtime
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: backend[0])
    box = make_box(old.studio, org_admin)
    yield page, base, box, backend, calls, errors


def start(box, backend, **kwargs):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import connections
    def run():
        try:
            return _start(box, backend, **kwargs)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(run).result(timeout=30)


def _start(box, backend, *, kind='analysis', title='Requested report', finish=True):
    if not getattr(box.session, '_turn_token', None) or not turns.owned(box.session).exists():
        assert turns.claim(box.session, 300)
    saved = create(box, files=[{'path': 'analysis.py', 'content': '# synthetic output only; no host execution'}] if kind == 'analysis' else FILES)
    box.response_identity, box.call_identity = work.digest([uuid.uuid4().hex]), 'reused-provider-call'
    args = dict(work_id=saved['work_id'], revision_id=saved['revision_id'], kind=kind)
    config = llm.LLMConfig.for_org(box.studio.org)
    box.session.state['_provider'] = {'identity': llm._connection_identity(config), 'messages': {}}
    box.session.transcript.extend([
        {'role': 'user', 'content': 'Explore the regional and channel observations' if kind == 'analysis' else 'Build ' + title},
        {'role': 'assistant', '_response_identity': box.response_identity, '_generation': str(box.session._turn_token),
         'content': [tool(name='run_private_source', id=box.call_identity, args=args)]}])
    from apps.assistant.answer_review import start as review_start
    review_start(box.session.state)
    turns.checkpoint(box.session)
    controller, wire, observer = backend
    if kind == 'analysis':
        wire.output = export_analysis_result(TABLES, notes=['Synthetic guest note: observations do not establish completeness.', '<script>Text only</script>'])
    else:
        report = synthetic_context(); report.config['name'] = title
        report.set_header(subtitle='Synthetic application journey · injected stopped output')
        wire.output = export_preview(report)
    accepted = private_runs.admit(box, args, runtime=controller)
    turns.release(box.session)
    if finish:
        assert private_runs.process_next(runtime=controller).code == 'succeeded'
    return accepted


def capture(page, name):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / name), full_page=False)


@pytest.mark.django_db(transaction=True)
def test_inline_two_tables_notes_restore_and_real_resume(journey):
    page, base, box, backend, calls, errors = journey
    start(box, backend)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    expect(page.locator('.assistant-source-table')).to_have_count(2)
    expect(page.locator('#assistantMessages')).to_contain_text('Synthetic guest note: observations do not establish completeness.')
    expect(page.locator('.assistant-source-table td').nth(3)).to_have_text('NULL (missing)')
    expect(page.locator('#privateReportPane')).to_be_hidden()
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert page.locator('[data-private-result] button').count() == 0
    assert page.locator('#assistantMessages script').count() == 0
    assert len(calls) == 1 and 'exploratory-code-cells' in str(calls[0][1])
    box.session.refresh_from_db()
    assert box.session.state['_answer_review']['mode'] == 'analysis'
    assert len(box.session.state['_answer_review']['evidence']) == 2
    page.locator('#assistantInput').fill('A retained draft')
    page.locator('[data-private-result]').evaluate("node => node.parentElement.scrollTop = node.offsetTop - node.parentElement.offsetTop")
    capture(page, 'analysis-desktop-1600x900.png')
    page.reload()
    expect(page.locator('.assistant-source-table')).to_have_count(2)
    expect(page.locator('#privateReportPane')).to_be_hidden()
    assert len(calls) == 1
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_named_analysis_real_metadata_results_and_draft(journey):
    page, base, box, backend, calls, errors = journey
    start(box, backend)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    expect(page.locator('.assistant-source-table')).to_have_count(2)
    expect(page.locator('#assistantSend')).to_have_text('Send')
    # Resume disclosed the typed result; reload discovers it through the real
    # freshly authorized selected-chat overview, without a result-route stub.
    overview_url = f'{base}/api/assistant/sessions/{box.session.pk}/work?page=1'
    # A previous document's in-flight overview can finish while reload begins.
    reloaded = False

    def on_navigation(frame):
        nonlocal reloaded
        if frame == page.main_frame:
            reloaded = True

    page.on('framenavigated', on_navigation)
    with page.expect_request(lambda request: reloaded and request.url == overview_url) as loaded:
        page.reload()
    page.remove_listener('framenavigated', on_navigation)
    overview = loaded.value.response()
    assert overview.status == 200
    row, = overview.json()['work']
    expect(page.locator('#privateWorkList li[data-work]')).to_have_count(1)
    assert row['output_kind'] == 'analysis' and row['conversation'] == box.session.pk
    assert row['label']
    assert row['result_url'] == f'/s/{box.studio.org.slug}/{box.studio.slug}/api/assistant/sessions/{box.session.pk}/results/{row["candidate"]}'
    page.locator('#assistantInput').fill('Continue this investigation')
    with page.expect_response(lambda r: r.url.endswith(row['result_url'])) as hydrated:
        page.locator(f'#privateWorkList li[data-work="{row["id"]}"] .assistant-work-open').click()
    assert hydrated.value.status == 200
    assert hydrated.value.request.headers['x-trellum-chat-purpose'] == 'workspace'
    expect(page.locator('#privateAnalysisContent')).to_contain_text('NULL (missing)')
    expect(page.locator('#privateAnalysisContent table')).to_have_count(2)
    expect(page.locator('#privateAnalysisContent .assistant-analysis-findings')).to_be_visible()
    expect(page.locator('#privateAnalysisContent .assistant-analysis-notes')).to_be_visible()
    expect(page.locator('#chatViewTitle')).to_have_text(row['label'])
    expect(page.locator('#privateReportPane')).to_be_hidden()
    assert page.locator('#privateAnalysisContent button').count() == 0
    assert page.locator('#privateAnalysisPane .assistant-analysis-toolbar button').count() == 3
    page.locator('#privateAnalysisBack').click()
    expect(page.locator('#assistantInput')).to_have_value('Continue this investigation')
    assert len(calls) == 1 and errors == []


@pytest.mark.django_db(transaction=True)
def test_report_resume_durable_prep_two_named_native_tabs(journey, fast_renderer):
    page, base, box, backend, calls, errors = journey
    start(box, backend, kind='report', title='Regional report')
    page.goto(base + f'/chat?conversation={box.session.pk}')
    # Opening an output during its active turn intentionally opens Chat beside it.
    expect(page.locator('#assistantMessages')).to_contain_text('The private report preparation is available below.')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    page.locator('#assistantMessages [data-private-result] button').last.click()
    expect(page.locator('#privateReportPane')).to_be_visible()
    expect(page.locator('#privateReportStatus')).to_contain_text('Preparing')
    assert private_preview.run_once()
    native = page.frame_locator('#privateReportFrame iframe')
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    native.locator('.ss-main').click()
    native.locator('.ss-option').filter(has_text='A').filter(has_not_text='B').click()
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    page.keyboard.press('Escape')
    page.locator('#privateReportChat').click()
    expect(page.locator('.authoring-overlay-open .assistant-msg.user .assistant-speaker').first).to_have_text('You')
    page.locator('#assistantInput').fill('Draft beside native report')
    page.locator('#privateOverlayClose').click()
    page.get_by_role('link', name='Portal', exact=True).click()
    page.wait_for_url(base + '/')
    page.get_by_role('link', name='AI workspace', exact=True).click()
    expect(native.locator('.fw-kpi-value')).to_have_text('40')
    expect(page.locator('#assistantInput')).to_have_value('Draft beside native report')
    box.session.refresh_from_db()
    start(box, backend, kind='report', title='Channel report')
    # Reload restores the selected report and keeps its conversation draft.
    page.reload()
    expect(page.locator('#assistantMessages [data-private-result] button')).to_have_count(2)
    page.locator('#privateReportClose').click()
    # The second result is opened explicitly after completion; it never steals the view.
    page.locator('#assistantMessages [data-private-result] button').last.click()
    expect(page.locator('#privateReportPane')).to_be_visible()
    assert private_preview.run_once()
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    page.locator('#privateReportClose').click()
    page.locator('#assistantMessages [data-private-result] button').first.click()
    expect(page.locator('#privateReportTabs [role=tab]')).to_have_count(2)
    expect(page.locator('#privateReportTabs')).to_contain_text('Regional report')
    expect(page.locator('#privateReportTabs')).to_contain_text('Channel report')
    page.locator('#privateWorkList .assistant-work-open').filter(has_text='Channel report').click()
    expect(page.locator('#privateReportFrame iframe[title*="Channel report"]')).to_be_visible(timeout=15000)
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1, timeout=15000)
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    capture(page, 'reports-desktop-1600x900.png')
    page.locator('#privateReportClose').click()
    page.reload()
    expect(page.locator('#privateReportPane')).to_be_hidden()
    expect(page.locator('#assistantMessages [data-private-result] button')).to_have_count(2)
    assert len(calls) == 2 and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_report_result_can_review_source_without_work_overview(journey, fast_renderer, automatic_reviews):
    from apps.studios.models import StudioRepo
    from apps.assistant.models import SourceReview
    page, base, box, backend, calls, errors = journey
    StudioRepo.objects.create(studio=box.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    start(box, backend, kind='report')
    # A secondary overview need not contain this report (another page, or stale).
    page.route('**/sessions/*/work?*', lambda route: route.fulfill(json={
        'work': [], 'page': 1, 'has_next': False, 'has_previous': False}))
    page.goto(base + f'/chat?conversation={box.session.pk}')
    page.locator('#assistantMessages [data-private-result] button').last.click()
    expect(page.locator('#privateReportPane')).to_be_visible()
    assert private_preview.run_once()  # Prepare the original report pane output.
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review')) as admitted:
        page.locator('#publicationReviewOpen').click()
    assert admitted.value.status == 202
    assert private_preview.run_once()  # Review binds its own native preparation.
    expect(page.locator('#compactPublication')).to_be_visible()
    page.locator('#compactTechnical summary').click()
    expect(page.locator('#compactFiles li')).to_have_count(2, timeout=15000)
    assert SourceReview.objects.filter(work__session=box.session).count() == 1
    assert len(calls) == 1 and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_mobile_new_inline_and_report_controls(journey, fast_renderer):
    page, base, box, backend, calls, errors = journey
    page.set_viewport_size({'width': 390, 'height': 844})
    start(box, backend)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    expect(page.locator('.assistant-source-table')).to_have_count(2)
    # Tables can arrive before the explanation releases its conversation turn.
    # Start the next report only once the current turn is ready for another send.
    expect(page.locator('#assistantSend')).to_have_text('Send')
    page.locator('[data-private-result]').evaluate("node => node.parentElement.scrollTop = node.offsetTop - node.parentElement.offsetTop")
    capture(page, 'analysis-mobile-390x844.png')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    box.session.refresh_from_db()
    start(box, backend, kind='report', title='Mobile regional report')
    page.reload()
    page.locator('#assistantMessages [data-private-result] button').last.click()
    expect(page.locator('#privateReportPane')).to_be_visible()
    assert private_preview.run_once()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    capture(page, 'report-mobile-390x844.png')
    toggle = page.locator('[data-console-toggle]')
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    page.locator('#privateChatView').click()
    expect(page.locator('#assistantInput')).to_be_visible()
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    page.locator('#privateWorkList li[data-work]').filter(has_text='Mobile regional report').locator('.assistant-work-open').click()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    assert errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_hidden_stop_and_stale_chat_do_not_replay_or_claim_stop(journey):
    page, base, box, backend, calls, errors = journey
    from apps.assistant.models import AgentRun
    accepted = start(box, backend, finish=False)
    status_path = '/private-runs/' + accepted['run_id']
    observed = []
    page.on('request', lambda request: observed.append((request.method, request.url)) if status_path in request.url else None)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>true}); document.dispatchEvent(new Event('visibilitychange'))")
    count = len(observed)
    page.wait_for_timeout(1300)
    assert len(observed) == count and calls == []
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>false}); document.dispatchEvent(new Event('visibilitychange'))")
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert AgentRun.objects.get(pk=accepted['run_id']).state == 'cancelled'
    assert sum(method == 'POST' for method, _ in observed) == 1
    box.session.refresh_from_db()
    next_run = start(box, backend, finish=False)
    other = AssistantSession.objects.create(user=box.actor, org=box.studio.org, studio=box.studio, purpose='workspace',
        title='Other chat', state={'transcript': [{'role': 'assistant', 'content': 'Unrelated conversation'}]})
    page.reload()
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    page.once('dialog', lambda dialog: dialog.accept())
    page.locator(f'#chatHistoryList a[data-conversation="{other.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Unrelated conversation')
    assert AgentRun.objects.get(pk=next_run['run_id']).state == 'accepted'
    assert not page.locator('[data-private-result]').count()
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_workspace_departure_during_private_wait_and_provider_continuation(journey, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import connections
    from threading import Event
    from apps.assistant.models import AgentRun
    from apps.assistant.private_run_models import PrivateRunContinuation

    page, base, box, backend, calls, errors = journey
    entered, finish = Event(), Event()
    def adapter(*args, **kwargs):
        calls.append(True)
        entered.set()
        assert finish.wait(20)
        yield {'type': 'keepalive'}
        yield response([tool(name='submit_answer', args={
            'mode': 'help', 'text': 'Saved after leaving the workspace.'})])
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    accepted = start(box, backend, finish=False)
    dialogs, posts = [], []
    page.on('dialog', lambda dialog: (dialogs.append(dialog.type), dialog.accept()))
    page.on('request', lambda request: posts.append(request.post_data_json) if request.url.endswith('/message') else None)
    try:
        page.goto(base + f'/chat?conversation={box.session.pk}')
        expect(page.locator('#assistantSend')).to_have_text('Stop')
        page.locator('#assistantInput').fill('Keep this while I check the portal')
        page.get_by_role('link', name='Portal', exact=True).click()
        page.wait_for_url(base + '/')
        assert AgentRun.objects.get(pk=accepted['run_id']).state == 'accepted'
        def finish_build():
            try:
                return private_runs.process_next(runtime=backend[0])
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(finish_build).result(timeout=30).code == 'succeeded'
        with page.expect_request('**/sessions/*/message'):
            page.go_back()
        assert entered.wait(5)
        page.get_by_role('link', name='Portal', exact=True).click()
        page.wait_for_url(base + '/')
        page.get_by_role('link', name='AI workspace', exact=True).click()
        expect(page.locator('#assistantSend')).to_have_text('Stop')
        expect(page.locator('#assistantInput')).to_have_value('Keep this while I check the portal')
        finish.set()
        expect(page.locator('#assistantMessages')).to_contain_text('Saved after leaving the workspace.')
        expect(page.locator('#assistantSend')).to_have_text('Send')
        page.reload()
        expect(page.locator('#assistantMessages .assistant-msg.user')).to_have_count(1)
        expect(page.locator('#assistantInput')).to_have_value('Keep this while I check the portal')
        assert posts == [{'purpose': 'workspace', 'resume_private_run': accepted['run_id']}]
        assert calls == [True] and PrivateRunContinuation.objects.get(run_id=accepted['run_id']).consumed
        assert not dialogs and not errors
    finally:
        finish.set()


@pytest.mark.django_db(transaction=True)
def test_lost_resume_response_reconciles_without_second_provider_request(journey):
    page, base, box, backend, calls, errors = journey
    start(box, backend)
    writes = []
    def lost(route):
        writes.append(route.request.post_data_json)
        if len(writes) > 1:
            route.continue_()
            return
        # The application consumes and saves the exact continuation, then the
        # response is lost between server and browser.
        reply = route.fetch()
        assert reply.ok
        route.abort('failed')
    # Keep interception installed while recovery reads start. Expiring the
    # last route at the disconnect can stall Chromium's immediate recovery GET.
    # Later writes reach the server and remain counted, so replay still fails.
    page.route('**/sessions/*/message', lost)
    # Measure recovery after the loss, independently of initial loading,
    # status polling and the server's completed continuation.
    with page.expect_event('requestfailed', predicate=lambda request:
            request.method == 'POST' and request.url == base + f'/api/assistant/sessions/{box.session.pk}/message',
            timeout=15000):
        page.goto(base + f'/chat?conversation={box.session.pk}')
    expect(page.locator('.assistant-source-table')).to_have_count(2)
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert len(writes) == len(calls) == 1 and 'resume_private_run' in writes[0]
    page.reload()
    expect(page.locator('.assistant-source-table')).to_have_count(2)
    assert len(writes) == len(calls) == 1 and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_two_tabs_observe_one_inflight_continuation(journey, monkeypatch):
    from threading import Event
    page, base, box, backend, calls, errors = journey
    entered, release = Event(), Event()
    def adapter(*args, **kwargs):
        calls.append(True); entered.set()
        assert release.wait(10)
        yield response([tool(name='submit_answer', args={'mode':'help','text':'The observations are available for exploration.'})])
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    start(box, backend)
    with page.expect_request('**/sessions/*/message'):
        page.goto(base + f'/chat?conversation={box.session.pk}')
    assert entered.wait(5)
    other = page.context.new_page()
    try:
        other.goto(base + f'/chat?conversation={box.session.pk}')
        expect(other.locator('.assistant-source-progress')).to_have_text('Preparing your answer…')
        release.set()
        expect(page.locator('.assistant-source-table')).to_have_count(2)
        expect(other.locator('.assistant-source-table')).to_have_count(2)
        expect(other.locator('#assistantSend')).to_have_text('Send')
        assert len(calls) == 1 and errors == []
    finally:
        release.set(); other.close()


@pytest.mark.django_db(transaction=True)
def test_unconfirmed_provider_continuation_is_not_replayed_on_reload(journey, monkeypatch):
    page, base, box, backend, calls, errors = journey
    def adapter(*args, **kwargs):
        calls.append(True)
        raise TimeoutError('synthetic ambiguous continuation')
        yield  # make the adapter a generator
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    start(box, backend)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    expect(page.locator('#assistantActivity')).to_contain_text('The explanation outcome is unconfirmed.')
    page.reload()
    expect(page.locator('#assistantActivity')).to_contain_text('The explanation outcome is unconfirmed.')
    assert len(calls) == 1 and errors == []


@pytest.mark.heavy
@pytest.mark.parametrize('result_count', [3, 12])
@pytest.mark.django_db(transaction=True)
def test_history_keeps_all_results_with_bounded_live_tables(journey, result_count):
    from apps.assistant.tests.test_private_results import disclosed
    from apps.assistant.private_results import descriptor
    page, base, box, backend, calls, errors = journey
    context = dict(studio=box.studio, actor=box.actor, session=box.session)
    for index in range(result_count):
        ref, _, _ = disclosed(context, tables=[{'label': f'Observations {index}', 'columns': ['value'],
                                              'rows': [] if index == result_count - 1 else [[index]] * 20}])
        box.session.transcript.append({'role':'tool', 'private_result': descriptor(ref, studio=box.studio, session=box.session)})
    box.session.save(update_fields=['state'])
    turns.release(box.session)
    reads = []
    page.on('request', lambda request: reads.append(request.url) if '/results/' in request.url else None)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    cards = page.locator('[data-private-result]')
    expect(cards).to_have_count(result_count)
    expect(cards.last).to_contain_text('No rows returned.')
    assert len(reads) <= 4
    for index in (0, result_count - 2, 1, result_count - 1):
        cards.nth(index).scroll_into_view_if_needed()
        expect(cards.nth(index).locator('caption')).to_have_text(f'Observations {index}')
        assert page.locator('[data-private-result] table').count() <= 4
        assert page.locator('[data-private-result] td').count() <= 80
    assert len(box.session.state['_private_results']) == result_count
    expect(cards).to_have_count(result_count)
    assert calls == [] and errors == []


@pytest.mark.parametrize('kind', ['analysis', 'report'])
@pytest.mark.django_db(transaction=True)
def test_requested_in_chat_to_worker_and_result(journey, fast_renderer, monkeypatch, kind):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import connections
    from apps.assistant import private_runtime
    from apps.assistant.models import WorkRevision
    page, base, box, backend, calls, errors = journey
    controller, wire, observer = backend
    answer_adapter = llm._adapter('synthetic')
    phase = []
    def adapter(*args, **kwargs):
        if not phase:
            phase.append('source')
            files = [{'path':'analysis.py','content':'# synthetic fixture; never executed on host'}] if kind == 'analysis' else FILES
            yield response([tool(name='create_private_source', args={'files':files})])
        elif len(phase) == 1:
            phase.append('run')
            revision = WorkRevision.objects.filter(work__session=box.session).latest('created_at')
            yield response([tool(name='run_private_source', args=dict(work_id=str(revision.work_id), revision_id=str(revision.pk), kind=kind))])
        else:
            yield from answer_adapter(*args, **kwargs)
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    # Internal trusted-controller injection only; no request or setting enables it.
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: controller)
    if kind == 'analysis':
        wire.output = export_analysis_result(TABLES, notes=['Synthetic result from a request typed in Chat.'])
    else:
        report = synthetic_context(); report.config['name'] = 'Report requested in Chat'
        wire.output = export_preview(report)
    turns.release(box.session)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    page.locator('#assistantInput').fill('Compare regional and channel observations' if kind == 'analysis' else 'Build a regional report')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-source-progress')).to_contain_text('queued')
    def tick():
        try:
            return private_runs.process_next(runtime=controller)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(tick).result(timeout=30).code == 'succeeded'
    if kind == 'analysis':
        expect(page.locator('.assistant-source-table')).to_have_count(2)
        expect(page.locator('#privateReportPane')).to_be_hidden()
    else:
        page.locator('#assistantMessages [data-private-result] button').last.click()
        expect(page.locator('#privateReportStatus')).to_contain_text('Preparing')
        assert private_preview.run_once()
        expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    box.session.refresh_from_db()
    assert len([e for e in box.session.transcript if e.get('role') == 'user' and not e.get('_internal')]) == 1
    assert phase == ['source','run'] and len(calls) == 1 and errors == []
    if kind == 'analysis':
        page.locator('[data-private-result]').evaluate("node => node.parentElement.scrollTop = node.offsetTop - node.parentElement.offsetTop")
    capture(page, 'chat-request-' + kind + '-desktop-1600x900.png')


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_delayed_normalized_read_cannot_enter_a_new_chat(journey):
    page, base, box, backend, calls, errors = journey
    start(box, backend)
    other = AssistantSession.objects.create(user=box.actor, org=box.studio.org, studio=box.studio, purpose='workspace',
        title='Separate conversation', state={'transcript':[{'role':'assistant','content':'Separate private conversation'}]})
    delayed = []
    def hold(route):
        delayed.append((route, route.fetch()))
        page.evaluate('window.__privateResultHeld = true')
    page.route('**/results/*', hold)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(page.locator('[data-private-result]')).to_have_count(1)
    page.wait_for_function('window.__privateResultHeld === true')
    assert delayed
    page.locator(f'#chatHistoryList a[data-conversation="{other.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Separate private conversation')
    for route, response_data in delayed:
        route.fulfill(response=response_data)
    assert page.locator('[data-private-result], .assistant-source-table').count() == 0
    assert errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_successful_resume_preserves_focused_table_during_reconciliation(journey):
    page, base, box, backend, calls, errors = journey
    start(box, backend)
    held = []
    def reconcile(route):
        held.append(route)
        page.evaluate('window.__reconcileHeld = true')
    page.route(f'{base}/api/assistant/sessions/{box.session.pk}?status=1', reconcile)
    page.goto(base + f'/chat?conversation={box.session.pk}')
    page.wait_for_function('window.__reconcileHeld === true')
    expect(page.locator('.assistant-source-table')).to_have_count(2)
    page.locator('#assistantInput').fill('Keep my draft')
    page.locator('.assistant-source-table').first.evaluate('(node) => { window.__focusedTable = node; node.focus(); }')
    assert len(held) == 1
    held[0].continue_()
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert page.evaluate('window.__focusedTable.isConnected && document.activeElement === window.__focusedTable')
    expect(page.locator('#assistantInput')).to_have_value('Keep my draft')
    assert len(calls) == 1 and errors == []


@pytest.mark.django_db(transaction=True)
def test_unbuilt_report_draft_shows_clear_explanation_instead_of_blank_pane(journey, settings, monkeypatch):
    from apps.assistant import private_runtime
    settings.TRELLUM_ANALYSIS_ENABLED = False
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: None)
    page, base, box, _backend, _calls, errors = journey
    work.create_work(
        files=FILES,
        dependencies=[],
        source_query_ids=[],
        studio=box.studio,
        actor=box.actor,
        session=box.session,
    )
    page.goto(base + f'/chat?conversation={box.session.pk}')
    output_card = page.locator('#assistantWorkOutputs .assistant-output-card').first
    expect(output_card).to_be_visible()
    expect(output_card).to_contain_text('Not built')
    expect(output_card.locator('.assistant-output-btn')).to_have_text('View status')
    open_btn = page.locator('#privateWorkList .assistant-work-open').first
    expect(open_btn).to_be_visible()
    open_btn.click()
    expect(page.locator('#privateReportPane')).to_be_visible()
    expect(page.locator('#privateReportPrepare')).to_be_hidden()
    state_card = page.locator('#privateReportFrame .assistant-draft-state')
    expect(state_card).to_be_visible()
    expect(state_card).to_contain_text('Saved source draft — no rendered preview')
    expect(state_card).to_contain_text('TRELLUM_ANALYSIS_ENABLED')
    expect(page.locator('#privateReportStatus')).to_contain_text('saved without a build')
    capture(page, 'unbuilt-draft-desktop-1600x900.png')
    state_card.locator('button', has_text='Back to chat').click()
    expect(page.locator('#privateReportPane')).to_be_hidden()
    expect(page.locator('#assistantInput')).to_be_visible()
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(base + f'/chat?conversation={box.session.pk}')
    toggle = page.locator('[data-console-toggle]')
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    page.locator('#privateWorkList .assistant-work-open').first.click()
    expect(page.locator('#privateReportFrame .assistant-draft-state')).to_be_visible()
    capture(page, 'unbuilt-draft-mobile-390x844.png')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert errors == []
