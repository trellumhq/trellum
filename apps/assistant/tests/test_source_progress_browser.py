"""Run the shipped assistant against synthetic source job/status streams."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright, expect
from django.conf import settings
from apps.assistant import llm
from apps.assistant.views import _widget_bundle
from apps.assistant.tests.test_message_sse import FakeResponse, TextBlock, ToolUseBlock, fake_llm  # noqa: F401
from apps.assistant.tests.test_workspace_browser import REAL_STREAM, workspace_browser  # noqa: F401

BASE = "http://reports.test/s/demo/casino"
JOB = "11111111-1111-1111-1111-111111111111"
STATUS = f"/s/demo/casino/api/assistant/sessions/7/source-queries/{JOB}"
EVIDENCE = {"kind": "source_query", "query_id": JOB, "source_id": 1, "assurance": "Exploratory query",
            "query": "SELECT total FROM analytics.sales", "executed_at": "2026-11-01T12:00:00Z",
            "columns": ["total", "unsafe"], "rows": [[42, '<img src=x onerror="window.pwned=1">' + "x" * 3000]],
            "truncated": True, "rows_returned": 1}


def stream(*events):
    return "".join("data: " + json.dumps(e) + "\n\n" for e in events)


@pytest.fixture
def source_browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


def mount(browser, *, history=False, malicious=False):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    posts, polls, cancellations = [], [], []
    pending = {"id": JOB, "status_url": STATUS if not malicious else "https://evil.invalid/steal"}
    # Accelerate only the job polling/backoff; leave UI/deadline timers intact.
    page.add_init_script("""const timer = window.setTimeout; window.setTimeout = (fn, ms, ...args) => timer(fn, ms >= 1000 && ms <= 10000 && !String(fn).includes('abort') ? 30 : ms, ...args);""")
    if history:
        page.add_init_script("localStorage.setItem('trellum-assistant-sessions', '{}')")
    def respond(route):
        path = route.request.url.removeprefix("http://reports.test").split("?", 1)[0]
        if path == "/api/assistant/widget.js":
            route.fulfill(body=_widget_bundle(), content_type="text/javascript; charset=utf-8")
        elif "/available" in path:
            route.fulfill(json={"available": True, "suggestions": []})
        elif path.endswith("/sessions"):
            if route.request.method == "POST":
                route.fulfill(json={"id": 7, "scope": "full", "report": None})
            else:
                route.fulfill(json={"sessions": [{"id": 7, "title": "Source history", "updated_at": 1}]})
        elif path.endswith("/sessions/7"):
            route.fulfill(json={"id": 7, "scope": "full", "report": None, "source_pending": pending if history else None,
                                "transcript": [{"role": "user", "content": "Totals?"},
                                               {"role": "tool", "provenance": EVIDENCE},
                                               {"role": "assistant", "content": "From history"}]})
        elif path.endswith("/message"):
            body = route.request.post_data_json
            posts.append(body)
            if body.get("resume_source_query"):
                route.fulfill(body=stream({"type": "source_evidence", "evidence": EVIDENCE},
                    {"type": "tool_result", "provenance": EVIDENCE},
                    {"type": "text_delta", "text": "There are 42 sales."}, {"type": "done"}, {"type": "turn_end"}), content_type="text/event-stream")
            else:
                route.fulfill(body=stream({"type": "source_wait", **pending}, {"type": "turn_end"}), content_type="text/event-stream")
        elif path == STATUS:
            if route.request.method == "POST":
                cancellations.append(True)
                route.fulfill(json={"id": JOB, "state": "running", "cancel_requested": True}, status=202)
            else:
                polls.append(True)
                route.fulfill(json={"id": JOB, "state": "succeeded" if len(polls) > 1 else "running"}, status=200 if len(polls) > 1 else 202)
        elif route.request.resource_type == "document":
            route.fulfill(body='<!doctype html><html><head><meta charset="utf-8"><style>body{font-family:Arial,sans-serif}</style></head><body><script src="/api/assistant/widget.js"></script></body></html>', content_type="text/html")
        else:
            route.fulfill(status=204)
    page.route("**/*", respond)
    page.goto(BASE + "/reports")
    page.locator("#assistantAsk").click()
    expect(page.locator("#assistantSend")).to_be_enabled()
    return page, posts, polls, cancellations


def test_pending_success_resumes_once_with_structured_escaped_evidence(source_browser):
    page, posts, polls, _ = mount(source_browser)
    try:
        page.locator("#assistantInput").fill("Totals?")
        page.locator("#assistantSend").click()
        expect(page.locator(".assistant-msg.assistant")).to_contain_text("42 sales")
        assert posts == [{"message": "Totals?", "page": {"path": "/s/demo/casino/reports", "title": ""}, "purpose": "portal", "context_refs": []}, {"resume_source_query": JOB, "purpose": "portal"}]
        assert len(polls) == 2
        assert page.locator(".assistant-msg.user").count() == 1
        assert page.locator(".assistant-source-evidence").count() == 1
        assert page.locator(".assistant-source-evidence img").count() == 0
        assert page.evaluate("window.pwned || 0") == 0
        expect(page.locator(".assistant-source-evidence")).to_contain_text("Truncated result")
        expect(page.locator(".assistant-source-table")).to_be_hidden()
        page.locator(".assistant-turn-work-summary").click()
        page.locator(".assistant-source-summary").click()
        expect(page.locator(".assistant-source-table")).to_be_visible()
        expect(page.locator(".assistant-source-table td").first).to_have_text("42")
        expect(page.locator("#assistantSend")).to_have_text("Send")
        artifacts = Path("/tmp/trellum-source-ui-review"); artifacts.mkdir(exist_ok=True)
        page.screenshot(path=str(artifacts / "source-evidence-desktop.png"))
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(300)
        page.screenshot(path=str(artifacts / "source-evidence-mobile.png"))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        page.close()


def test_invalid_model_status_url_is_never_fetched(source_browser):
    page, posts, polls, _ = mount(source_browser, malicious=True)
    try:
        page.locator("#assistantInput").fill("Totals?")
        page.locator("#assistantSend").click()
        expect(page.locator(".assistant-source-progress")).to_contain_text("invalid status address")
        assert not polls and len(posts) == 1
    finally:
        page.close()


def test_cancel_once_and_keep_actual_terminal_outcome(source_browser):
    page, posts, polls, cancellations = mount(source_browser)
    try:
        # Hold the first status read: cancelling must abort it, then reconcile.
        page.add_init_script("void 0")
        page.evaluate("""window.sourceReads=[]; const original=fetch; window.fetch=function(url, opts) {
          if(String(url).includes('/source-queries/') && (!opts || !opts.method)) {
            return new Promise((resolve,reject)=>{sourceReads.push({resolve,signal:opts.signal}); opts.signal.addEventListener('abort',()=>reject(new DOMException('Aborted','AbortError')));});
          } return original(url,opts);
        };""")
        page.locator("#assistantInput").fill("Totals?")
        page.locator("#assistantSend").click()
        page.wait_for_function("sourceReads.length===1")
        page.locator("#assistantSend").click()
        page.wait_for_function("sourceReads[0].signal.aborted")
        expect(page.locator(".assistant-source-progress")).to_contain_text("Waiting for the source to confirm")
        page.locator("#assistantSend").click()
        page.wait_for_function("sourceReads.length===2")
        page.evaluate("sourceReads[1].resolve(new Response(JSON.stringify({id:'" + JOB + "',state:'succeeded'})))")
        expect(page.locator(".assistant-msg.assistant")).to_contain_text("42 sales")
        assert len(cancellations) == 1
    finally:
        page.close()


def hold_status(page):
    page.evaluate("""window.sourceReads=[]; const original=fetch; window.fetch=function(url, opts) {
      if(String(url).includes('/source-queries/') && (!opts || !opts.method)) {
        return new Promise((resolve)=>sourceReads.push({resolve,signal:opts.signal}));
      } return original(url,opts);
    };""")


def test_hidden_panel_and_session_switch_abort_and_discard_stale_status(source_browser):
    page, posts, polls, _ = mount(source_browser)
    try:
        hold_status(page)
        page.locator('#assistantInput').fill('Totals?')
        page.locator('#assistantSend').click()
        page.wait_for_function('sourceReads.length===1')
        page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,value:true}); document.dispatchEvent(new Event('visibilitychange'))")
        assert page.evaluate('sourceReads[0].signal.aborted')
        page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,value:false}); document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_function('sourceReads.length===2')
        page.locator('#assistantClose').click()
        assert page.evaluate('sourceReads[1].signal.aborted')
        page.locator('#assistantAsk').click()
        page.wait_for_function('sourceReads.length===3')
        page.locator('#assistantNew').click()
        assert page.evaluate('sourceReads[2].signal.aborted')
        page.evaluate("sourceReads.forEach(r=>r.resolve(new Response(JSON.stringify({id:'" + JOB + "',state:'succeeded'}))))")
        expect(page.locator('#assistantMessages')).to_contain_text('New conversation started')
        assert not page.locator('.assistant-source-evidence').count()
        assert len(posts) == 1
    finally:
        page.close()


def test_history_pending_resumes_without_a_new_user_bubble(source_browser):
    page, posts, polls, _ = mount(source_browser, history=True)
    try:
        page.locator('#assistantHistory').click()
        page.get_by_role('menuitem').first.click()
        expect(page.locator('.assistant-msg.assistant').last).to_contain_text('42 sales')
        assert posts == [{'resume_source_query': JOB, 'purpose': 'portal'}]
        assert page.locator('.assistant-msg.user').count() == 1
        assert page.locator('.assistant-source-evidence').count() == 1
    finally:
        page.close()


def test_lost_resume_response_reconciles_history_without_replaying_question(source_browser):
    page, posts, polls, _ = mount(source_browser)
    try:
        page.evaluate("""const original=fetch; window.fetch=function(url,opts) {
          if(String(url).endsWith('/message') && JSON.parse(opts.body).resume_source_query) {
            return Promise.reject(new TypeError('network lost'));
          } return original(url,opts);
        };""")
        page.locator('#assistantInput').fill('Totals?')
        page.locator('#assistantSend').click()
        expect(page.locator('.assistant-msg.assistant')).to_contain_text('From history')
        expect(page.locator('#assistantSend')).to_have_text('Send')
        assert len(posts) == 1
        assert page.locator('.assistant-source-evidence').count() == 1
    finally:
        page.close()


def test_resume_busy_retries_quietly_and_followup_read_uses_new_job(source_browser):
    page, posts, polls, _ = mount(source_browser)
    second = '22222222-2222-2222-2222-222222222222'
    resume_posts = []
    def messages(route):
        data = route.request.post_data_json
        if not data.get('resume_source_query'):
            route.fallback()
            return
        resume_posts.append(data)
        if len(resume_posts) == 1:
            route.fulfill(status=409, json={'error': 'Still running'})
        elif data['resume_source_query'] == JOB:
            route.fulfill(content_type='text/event-stream', body=stream(
                {'type': 'source_evidence', 'evidence': EVIDENCE},
                {'type': 'source_wait', 'id': second, 'status_url': STATUS.replace(JOB, second)},
                {'type': 'turn_end'}))
        else:
            route.fulfill(content_type='text/event-stream', body=stream(
                {'type': 'source_evidence', 'evidence': {**EVIDENCE, 'query_id': second}},
                {'type': 'text_delta', 'text': 'Investigation complete.'}, {'type': 'done'}, {'type': 'turn_end'}))
    page.route('**/message', messages)
    page.route('**/sessions/7', lambda route: route.fulfill(json={
        'id': 7, 'scope': 'full', 'source_pending': {'id': JOB, 'status_url': STATUS}, 'transcript': []}))
    page.route('**/source-queries/' + second, lambda route: route.fulfill(json={'id': second, 'state': 'succeeded'}))
    try:
        page.locator('#assistantInput').fill('Totals?')
        page.locator('#assistantSend').click()
        expect(page.locator('.assistant-msg.assistant')).to_contain_text('Investigation complete')
        assert [p['resume_source_query'] for p in resume_posts] == [JOB, JOB, second]
        assert len(posts) == 1
        assert page.locator('.assistant-msg.user').count() == 1
        assert page.locator('.assistant-source-evidence').count() == 2
    finally:
        page.close()


def test_revoked_conversation_stops_reconciliation(source_browser):
    page, posts, polls, _ = mount(source_browser)
    reads = []
    def revoked(route):
        reads.append(True)
        route.fulfill(status=403, json={"error": "Source access changed"})
    page.route('**/sessions/7', revoked)
    page.evaluate("""const original=fetch; window.fetch=function(url,opts) {
      if(String(url).endsWith('/message') && JSON.parse(opts.body).resume_source_query)
        return Promise.reject(new TypeError('network lost'));
      return original(url,opts);
    };""")
    try:
        page.locator('#assistantInput').fill('Totals?')
        page.locator('#assistantSend').click()
        expect(page.locator('.assistant-source-progress')).to_contain_text('no longer accessible')
        expect(page.locator('#assistantSend')).to_have_text('Send')
        page.wait_for_timeout(150)
        assert len(reads) == 1
        assert len(posts) == 1
    finally:
        page.close()


def test_approved_metric_card_uses_tool_values_and_shows_definition_context(source_browser):
    page, posts, polls, _ = mount(source_browser)
    metric = dict(kind="metric_query", evidence_id="metric-evidence-1", metric_id="revenue", rows=[[123.45]],
                  columns=["value"], unit="money", currency="EUR", completeness="complete", generated_at="2026-11-01T12:00:00Z",
                  period={"start": "2026-10-01", "end": "2026-11-01", "bounds": "[start,end)"}, timezone="Europe/Amsterdam",
                  report="sales", dataset_id="daily", build_id="build-123", fingerprint="v1:test", definition_hash="definition-1")
    page.route('**/message', lambda route: route.fulfill(content_type='text/event-stream', body=stream(
        {"type": "tool_result", "provenance": metric}, {"type": "text_delta", "text": "The table shows the calculated amount."},
        {"type": "done"}, {"type": "turn_end"})))
    try:
        page.locator('#assistantInput').fill('Revenue?')
        page.locator('#assistantSend').click()
        card = page.locator('.assistant-source-evidence')
        expect(card).to_contain_text('Approved calculation')
        expect(card).to_contain_text('EUR')
        expect(card.locator('td')).to_have_text('123.45')
        card.locator('summary').click()
        expect(card).to_contain_text('build-123')
        assert card.locator('img').count() == 0
        artifacts = Path('/tmp/trellum-source-ui-review'); artifacts.mkdir(exist_ok=True)
        page.screenshot(path=str(artifacts / 'metric-evidence-desktop.png'))
        page.set_viewport_size({'width': 390, 'height': 844})
        page.screenshot(path=str(artifacts / 'metric-evidence-mobile.png'))
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    finally:
        page.close()


def test_repeated_guidance_tool_chips_collapse_in_turn(source_browser):
    page, _, _, _ = mount(source_browser)
    page.route('**/message', lambda route: route.fulfill(content_type='text/event-stream', body=stream(
        {"type": "tool_use", "id": "g1", "name": "private_source_guidance"},
        {"type": "tool_result", "id": "g1", "name": "private_source_guidance", "is_error": False},
        {"type": "tool_use", "id": "g2", "name": "private_source_guidance"},
        {"type": "tool_result", "id": "g2", "name": "private_source_guidance", "is_error": False},
        {"type": "tool_use", "id": "q1", "name": "query_source"},
        {"type": "tool_result", "id": "q1", "name": "query_source", "is_error": False},
        {"type": "tool_use", "id": "g3", "name": "private_source_guidance"},
        {"type": "tool_result", "id": "g3", "name": "private_source_guidance", "is_error": False},
        {"type": "text_delta", "text": "Draft ready."},
        {"type": "done"},
        {"type": "turn_end"},
    )))
    try:
        page.locator('#assistantInput').fill('Build a report')
        page.locator('#assistantSend').click()
        expect(page.locator('.assistant-msg.assistant')).to_contain_text('Draft ready.')
        guidance_chips = page.locator('.assistant-tool[data-tool="private_source_guidance"]')
        assert guidance_chips.count() == 1
        expect(guidance_chips.first).to_have_class('assistant-tool done')
        expect(guidance_chips.first).to_have_text('Reading report guidance')
    finally:
        page.close()


def test_multiple_exploratory_queries_group_into_one_compact_disclosure(source_browser):
    page, _, _, _ = mount(source_browser)
    q1 = dict(kind="source_query", query_id="q-1", source_name="commerce_warehouse",
              columns=["total"], rows=[[42]], rows_returned=1, truncated=False, query="SELECT 42 AS total")
    q2 = dict(kind="source_query", query_id="q-2", source_name="commerce_warehouse",
              columns=["refunds"], rows=[[10], [20]], rows_returned=2, truncated=False, query="SELECT 10 AS refunds")
    page.route('**/message', lambda route: route.fulfill(content_type='text/event-stream', body=stream(
        {"type": "source_evidence", "evidence": q1},
        {"type": "source_evidence", "evidence": q2},
        {"type": "text_delta", "text": "Assistant analysis (model assessment; referenced values rendered from evidence):\n\nNet total is 42.\n\nInterpretation (model assessment): Check net total.\n\nBusiness analysis (model assessments; unknown items remain exploratory):\n- reconciliation (assessed): Checked."},
        {"type": "done"},
        {"type": "turn_end"},
    )))
    try:
        page.locator('#assistantInput').fill('Check totals')
        page.locator('#assistantSend').click()
        turn_work = page.locator('.assistant-turn-work')
        expect(turn_work).to_be_visible()
        assert not turn_work.evaluate('el => el.open')
        expect(turn_work.locator('.assistant-turn-work-meta')).to_contain_text('2 queries')
        turn_work.locator('.assistant-turn-work-summary').click()
        group = page.locator('.assistant-source-group')
        expect(group).to_be_visible()
        expect(group.locator('.assistant-source-group-summary')).to_contain_text('commerce_warehouse · 2 queries')
        expect(group.locator('.assistant-source-evidence-exploratory')).to_have_count(2)
        group.locator('.assistant-source-group-summary').click()
        expect(group).to_contain_text('1 row returned')
        expect(group).to_contain_text('2 rows returned')
        details = page.locator('.assistant-msg.assistant .assistant-review-details')
        expect(details).to_be_visible()
        assert not details.evaluate('el => el.open')
        expect(page.locator('.assistant-msg.assistant')).to_contain_text('Net total is 42.')
        # Expanding a disclosure near the bottom of #assistantMessages scrolls its content into view.
        page.evaluate("""() => {
            const box = document.getElementById('assistantMessages');
            box.style.height = '180px';
            box.style.overflowY = 'auto';
            box.scrollTop = box.scrollHeight;
        }""")
        before = page.evaluate("document.getElementById('assistantMessages').scrollTop")
        details.locator('.assistant-review-summary').click()
        page.wait_for_function(
            "prev => document.getElementById('assistantMessages').scrollTop > prev",
            arg=before,
            timeout=3000,
        )
    finally:
        page.close()


def test_clarification_prompt_dock_supports_options_and_custom_answer(source_browser):
    page, _, _, _ = mount(source_browser)
    sent_messages = []

    def handle_message(route):
        payload = json.loads(route.request.post_data or '{}')
        sent_messages.append(payload.get('message', ''))
        if len(sent_messages) == 1:
            route.fulfill(content_type='text/event-stream', body=stream(
                {"type": "text_delta", "text": "Clarification (assistant-authored):\n\nWhich source and period should I use?"},
                {
                    "type": "done",
                    "stop_reason": "stop",
                    "clarification": {
                        "fields": ["source", "period"],
                        "questions": [
                            {
                                "id": "source",
                                "header": "Data source",
                                "question": "Use [Store Health](/s/demo/demo/r/store-health/) for **sales data** or [other](https://example.net/)?",
                                "options": [
                                    {"label": "Commerce warehouse", "description": "Orders and refunds"},
                                    {"label": "Synthetic demo sales"},
                                ],
                            },
                            {
                                "id": "period",
                                "header": "Period",
                                "question": "Which reporting period should it cover?",
                                "options": [
                                    {"label": "Recent rolling month"},
                                    {"label": "Month to date"},
                                ],
                            },
                        ],
                    },
                },
                {"type": "turn_end"},
            ))
        else:
            route.fulfill(content_type='text/event-stream', body=stream(
                {"type": "text_delta", "text": "Got it, building your report now."},
                {"type": "done", "stop_reason": "stop"},
                {"type": "turn_end"},
            ))

    page.route('**/message', handle_message)
    try:
        page.locator('#assistantInput').fill('Build a revenue report')
        page.locator('#assistantSend').click()
        dock = page.locator('#assistantClarify')
        expect(dock).to_be_visible()
        expect(dock.get_by_role('link', name='Store Health')).to_have_attribute('href', '/s/demo/demo/r/store-health/')
        expect(dock.get_by_role('link', name='other')).to_have_count(0)
        expect(dock.locator('.assistant-clarify-q strong')).to_have_text('sales data')
        expect(dock.get_by_role('textbox')).to_have_count(0)
        # The clarification tab attaches to the composer without overlapping the latest message.
        geom = page.evaluate("""() => {
            const box = document.getElementById('assistantMessages').getBoundingClientRect();
            const msg = document.querySelector('.assistant-msg.assistant').getBoundingClientRect();
            const dockEl = document.getElementById('assistantClarify');
            const inpEl = document.querySelector('.assistant-input-row');
            return {
                msgTop: msg.top, boxTop: box.top, boxBottom: box.bottom,
                dockBottom: dockEl.offsetTop + dockEl.offsetHeight, inpTop: inpEl.offsetTop,
            };
        }""")
        assert geom['msgTop'] >= geom['boxTop'] - 2 and geom['msgTop'] < geom['boxBottom']
        assert abs(geom['dockBottom'] - geom['inpTop']) <= 1
        # Iconized copy/pin buttons render SVG icons with accessible labels.
        expect(page.locator('.assistant-actions .assistant-copy svg')).to_have_count(1)
        expect(page.locator('.assistant-actions .assistant-pin svg')).to_have_count(1)
        # Pick option A on question 1 -> advances to question 2; type custom answer on question 2 -> Send.
        dock.locator('.assistant-clarify-opt').first.click()
        expect(dock).to_contain_text('Which reporting period should it cover?')
        composer = page.locator('#assistantInput')
        composer.fill('Last 14 complete days')
        dock.get_by_role('button', name='Back', exact=True).click()
        expect(composer).to_have_value('')
        expect(dock.get_by_role('radio', name='Commerce warehouse Orders and refunds')).to_be_checked()
        composer.press('Enter')
        expect(composer).to_have_value('Last 14 complete days')
        composer.press('Enter')
        expect(dock).to_be_hidden()
        expect(page.locator('.assistant-msg.assistant').last).to_contain_text('Got it, building your report now.')
        assert 'Data source: Commerce warehouse' in sent_messages[1]
        assert 'Period: Last 14 complete days' in sent_messages[1]
    finally:
        page.close()


def test_worker_owned_reads_reconcile_saved_answer_without_resume_post(source_browser):
    page, posts, _, _ = mount(source_browser)
    second = "22222222-2222-2222-2222-222222222222"
    second_status = STATUS.replace(JOB, second)
    history_reads = []

    def message(route):
        posts.append(route.request.post_data_json)
        route.fulfill(content_type="text/event-stream", body=stream(
            {"type": "source_wait", "id": JOB, "status_url": STATUS, "server_owned": True}, {"type": "turn_end"}))

    def history(route):
        history_reads.append(True)
        ready = len(history_reads) >= 3
        route.fulfill(json={
            "id": 7, "scope": "full", "in_flight": len(history_reads) == 1,
            "source_pending": None if len(history_reads) != 2 else {
                "id": second, "status_url": second_status, "server_owned": True},
            "transcript": [{"role": "user", "content": "Totals?"}] + (
                [{"role": "assistant", "content": "The finished reply."}] if ready else []),
        })

    page.route("**/message", message)
    page.route("**/sessions/7", history)
    page.route("**" + second_status, lambda route: route.fulfill(json={"id": second, "state": "succeeded"}))
    try:
        page.locator("#assistantInput").fill("Totals?")
        page.locator("#assistantSend").click()
        expect(page.locator(".assistant-msg.assistant")).to_contain_text("The finished reply.")
        assert len(history_reads) == 3
        assert [post.get("message") for post in posts] == ["Totals?"]
        assert page.locator(".assistant-msg.user").count() == 1
    finally:
        page.close()


@pytest.mark.django_db(transaction=True)
def test_live_sse_ask_clarification_renders_dock_survives_reload_and_submits_answer(
    workspace_browser, monkeypatch, fake_llm
):
    page, base, _, _, errors = workspace_browser
    monkeypatch.setattr(llm, "stream_turn", REAL_STREAM)
    fake_llm(
        FakeResponse([ToolUseBlock("c1", "ask_clarification", {
            "fields": ["metric", "period"],
            "questions": [
                {
                    "header": "Metric",
                    "question": "Which revenue metric should I check?",
                    "options": [
                        {"label": "Gross revenue (€)", "description": "Before VAT and refunds"},
                        {"label": "Net revenue (€)", "description": "After VAT and refunds"},
                    ],
                },
                {
                    "header": "Period",
                    "question": "Which date range should I use?",
                    "options": [
                        {"label": "Last 7 days"},
                        {"label": "Last 30 days"},
                    ],
                },
            ],
        })], "tool_use"),
        FakeResponse([TextBlock("Which revenue metric and date range would you like to inspect?")]),
        FakeResponse([TextBlock("Net revenue for the last 30 days was **€42,000.00**.")]),
    )
    sent_bodies = []
    page.on("request", lambda req: sent_bodies.append(req.post_data_json) if req.method == "POST" and req.url.endswith("/message") else None)

    page.goto(base + "/chat")
    page.locator("#assistantInput").fill("How is the revenue?")
    page.locator("#assistantSend").click()

    dock = page.locator("#assistantClarify")
    expect(dock).to_be_visible()
    expect(dock).to_contain_text("Which revenue metric should I check?")
    page.wait_for_url("**/chat?conversation=*")

    page.reload()
    expect(dock).to_be_visible()
    expect(dock).to_contain_text("Metric")
    expect(dock).to_contain_text("Period")

    dock.locator(".assistant-clarify-opt", has_text="Net revenue (€)").click()
    expect(dock).to_contain_text("Which date range should I use?")
    dock.locator(".assistant-clarify-opt", has_text="Last 30 days").click()
    page.locator("#assistantSend").click()

    expect(dock).to_be_hidden()
    expect(page.locator("#assistantMessages")).to_contain_text("€42,000.00")
    assert len(sent_bodies) == 2
    assert sent_bodies[1]["message"] == "Metric: Net revenue (€)\nPeriod: Last 30 days"
    assert errors == []
