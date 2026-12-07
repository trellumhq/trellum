"""Chromium checks for zero-flash report swaps and smooth chat transitions."""
import json

from playwright.sync_api import expect
import pytest

from apps.assistant import private_preview as previews
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    synthetic_candidate,
    trusted_install,
)
from apps.assistant.tests.test_workspace_browser import author_workspace_browser, workspace_browser  # noqa: F401
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context


def _sse_body(*events):
    return "".join(f"data: {json.dumps(ev)}\n\n" for ev in events)


@pytest.mark.django_db(transaction=True)
def test_live_nodes_clear_data_live_after_settle(workspace_browser):
    page, base, _old, _turns, errors = workspace_browser
    page.locator("#assistantInput").fill("Compare regions")
    page.locator("#assistantSend").click()
    expect(page.locator(".assistant-source-table td").last).to_have_text("42")
    expect(page.locator("#assistantSend")).to_have_text("Send")
    # One-shot live entrance attributes must clear after settling so reopening
    # the authoring overlay never replays opacity:0 across existing turns.
    page.wait_for_function("() => document.querySelectorAll('#assistantMessages [data-live]').length === 0")
    page.reload()
    expect(page.locator(".assistant-source-table td").last).to_have_text("42")
    assert page.locator("#assistantMessages [data-live]").count() == 0
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_clarification_done_hides_activity_before_dock_opens(workspace_browser):
    page, _base, _old, _turns, errors = workspace_browser
    clarify_payload = {
        "fields": ["scope"],
        "questions": [
            {
                "id": "scope",
                "header": "Scope",
                "question": "Which region scope should I analyze?",
                "options": [
                    {"label": "All regions", "description": "Compare all regions"},
                    {"label": "North only", "description": "Focus on North"},
                ],
            }
        ],
    }

    def fulfill_clarify(route):
        route.fulfill(
            content_type="text/event-stream",
            body=_sse_body(
                {"type": "turn_start"},
                {"type": "text_delta", "text": "Which slice should I inspect?"},
                {"type": "done", "stop_reason": "stop", "clarification": clarify_payload},
            ),
        )

    page.route("**/sessions/*/message", fulfill_clarify)
    page.evaluate(
        """() => {
            window.__clarifySawVisibleActivity = false;
            const dock = document.getElementById('assistantClarify');
            const act = document.getElementById('assistantActivity');
            const obs = new MutationObserver(() => {
                if (dock && !dock.hidden && act && !act.hidden) {
                    window.__clarifySawVisibleActivity = true;
                }
            });
            obs.observe(dock, { attributes: true, attributeFilter: ['hidden'] });
            obs.observe(act, { attributes: true, attributeFilter: ['hidden'] });
        }"""
    )

    page.locator("#assistantInput").fill("Why did delays spike?")
    page.locator("#assistantSend").click()

    expect(page.locator("#assistantClarify")).to_be_visible()
    expect(page.locator("#assistantActivity")).to_be_hidden()
    assert page.evaluate("() => window.__clarifySawVisibleActivity") is False
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_native_frame_preserve_previous_retains_frame_until_reveal(
    author_workspace_browser, fast_renderer, settings
):
    page, base, chat, _turns, errors = author_workspace_browser
    settings.CSP_REPORT_ONLY = False
    ctx = {"studio": chat.studio, "actor": chat.user, "session": chat}
    item = synthetic_candidate(ctx)
    job = previews.admit(item[2], idempotency_key="smooth-swap-v1", **ctx)
    assert previews.run_once()
    payload_v1 = previews.deliver(job.pk, **ctx)

    doc_v2 = json.loads(export_preview(synthetic_context()))
    doc_v2["title"] = "Synthetic audience preview v2"
    for dataset in doc_v2["datasets"]:
        value_idx = next(i for i, c in enumerate(dataset["columns"]) if c["name"] == "value")
        for row in dataset["rows"]:
            row[value_idx] *= 10
    item_v2 = synthetic_candidate(ctx, value=json.dumps(doc_v2).encode())
    job_v2 = previews.admit(item_v2[2], idempotency_key="smooth-swap-v2", **ctx)
    assert previews.run_once()
    payload_v2 = previews.deliver(job_v2.pk, **ctx)
    assert payload_v1 and payload_v2

    page.goto(base + f"/chat?conversation={chat.pk}")
    row_v1 = page.locator(f'#privateWorkList li[data-work="{item[0].pk}"] .assistant-work-open')
    row_v1.click()
    native = page.frame_locator("#privateReportFrame iframe")
    expect(native.locator(".fw-kpi-value")).to_have_text("100")
    page.wait_for_function(
        """() => {
            const box = document.getElementById('privateReportFrame');
            const f = box && box.querySelector('iframe');
            return !!(box && box.dataset.nativeFit === 'true' && f && getComputedStyle(f).opacity === '1' && getComputedStyle(f).visibility !== 'hidden');
        }"""
    )

    page.evaluate(
        """() => {
            const box = document.getElementById('privateReportFrame');
            window.__v1Frame = box.querySelector('iframe');
            window.__swapGapSeen = false;
            const check = () => {
                const frames = Array.from(box.querySelectorAll('iframe'));
                const anyVisible = frames.some(f => f.style.opacity !== '0' && f.style.visibility !== 'hidden');
                if (!anyVisible) window.__swapGapSeen = true;
            };
            new MutationObserver(check).observe(box, {
                childList: true,
                subtree: true,
                attributes: true,
                attributeFilter: ['style', 'srcdoc']
            });
        }"""
    )

    page.evaluate(
        """(payload) => {
            const box = document.getElementById('privateReportFrame');
            window.TrellumNativeFrame(box, payload, true, {
                preservePrevious: true,
                state: { pageScroll: 0 }
            });
        }""",
        payload_v2,
    )

    page.wait_for_function(
        "() => document.getElementById('privateReportFrame')?.dataset.nativeFit === 'true' && "
        "document.querySelectorAll('#privateReportFrame iframe').length === 1"
    )
    expect(native.locator(".fw-kpi-value")).to_have_text("1.0k")
    assert page.evaluate("() => document.querySelector('#privateReportFrame iframe') !== window.__v1Frame")
    assert page.evaluate("() => window.__swapGapSeen") is False
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_workspace_report_header_is_compact_and_vertically_aligned(
    author_workspace_browser, fast_renderer, settings
):
    page, base, chat, _turns, errors = author_workspace_browser
    settings.CSP_REPORT_ONLY = False
    ctx = {"studio": chat.studio, "actor": chat.user, "session": chat}
    item = synthetic_candidate(ctx)
    job = previews.admit(item[2], idempotency_key="compact-header-v1", **ctx)
    assert previews.run_once()
    assert previews.deliver(job.pk, **ctx)

    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(base + f"/chat?conversation={chat.pk}")
    page.locator(f'#privateWorkList li[data-work="{item[0].pk}"] .assistant-work-open').click()
    page.wait_for_function(
        "() => document.getElementById('privateReportFrame')?.dataset.nativeFit === 'true' && "
        "document.querySelectorAll('#privateReportFrame iframe').length === 1"
    )
    metrics = page.evaluate(
        """() => {
            const h1 = document.getElementById('chatViewTitle');
            const summary = document.querySelector('.assistant-privacy summary');
            const heading = document.querySelector('.assistant-workspace-heading');
            const toolbar = document.querySelector('#privateReportPane .assistant-report-toolbar');
            const h1Rect = h1.getBoundingClientRect();
            const sumRect = summary.getBoundingClientRect();
            const headRect = heading.getBoundingClientRect();
            const barRect = toolbar.getBoundingClientRect();
            return {
                h1MarginBottom: getComputedStyle(h1).marginBottom,
                h1CenterY: h1Rect.top + h1Rect.height / 2,
                sumCenterY: sumRect.top + sumRect.height / 2,
                chromeHeight: barRect.bottom - headRect.top,
            };
        }"""
    )
    assert metrics["h1MarginBottom"] == "0px", metrics
    assert abs(metrics["h1CenterY"] - metrics["sumCenterY"]) <= 2.0, metrics
    assert metrics["chromeHeight"] <= 112.0, metrics
    assert errors == []
