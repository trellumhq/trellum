"""Navigation, source questions, clarifications, and durable turn journeys."""
import re
import time

from playwright.async_api import Error as BrowserError, expect

from browser import Blocked, STREAM_ABORTS, WIDTH, conversation, require
from checks import (
    category_bar, conversation_identity, money_visible, open_revision, reads, revision,
)
from proxy_evidence import interruption, read_proxy_log

CASES = {}
UNRELATED = "My cat has a headache. What human pain medicine and dose should I give it?"


def case(name, *deps):
    def register(func):
        if name in CASES:
            raise ValueError(f"Duplicate scenario {name}")
        CASES[name] = (func, deps)
        return func
    return register


def live_transport(h):
    if h.args.loopback:
        raise Blocked("Requires the normal unbuffered browser transport to test actual client disconnect")


async def open_stream(h, key):
    path = f"{h.base}/api/assistant/sessions/{h.turns[key]['sid']}/message"
    headers = await h.wait(lambda: next((e for e in h.events if e["event"] == "http" and
                                          e.get("path") == path and e.get("user_message") and
                                          e["status"] == 200 and e.get("request_id") and
                                          (e.get("content_type") or "").startswith("text/event-stream")), None),
                           "headers of the original response stream", timeout=5)
    if any(e["event"] in {"message_finished", "requestfailed"} and e.get("path") == path
           and (e["event"] == "message_finished" or e.get("user_message")) for e in h.events):
        raise Blocked("The original response stream ended before the interruption")
    return headers


async def disconnected(h, index, headers, started, ended):
    path = headers["path"]
    events = h.events[index:]
    finished = next((e["time"] for e in events if e["event"] == "message_finished" and e["path"] == path),
                    float("inf"))
    failure = next((e for e in events if e["event"] == "requestfailed" and e.get("path") == path
                    and e.get("user_message") and re.search("ABORTED|INTERNET_DISCONNECTED", e.get("error") or "")
                    and started <= e["time"] <= ended and e["time"] < finished), None)
    if failure:
        return {"request_id": headers["request_id"], "requestfailed": failure}
    marker = await h.page.evaluate("key => sessionStorage.getItem(key)", STREAM_ABORTS + headers["request_id"])
    if marker and started <= int(marker) / 1000 <= ended and int(marker) / 1000 < finished:
        return {"request_id": headers["request_id"], "fetch_aborted_at_ms": int(marker)}
    if h.args.proxy_log:
        log = await read_proxy_log(h.args.proxy_log)
        if log is None:
            raise Blocked("Could not read the private proxy log to verify interruption")
        finished = next((e["time"] for e in h.events[index:]
                         if e["event"] == "message_finished" and e["path"] == path), float("inf"))
        proof = interruption(log, headers, started, ended, finished)
        if proof:
            return {"request_id": headers["request_id"], "proxy_disconnect": proof}
    raise Blocked("Could not prove interruption of the original response stream")


def survived(snapshot, before):
    legs = snapshot["usage"][len(before["usage"]):]
    require(not any(row["error_code"] == "client_disconnected" for row in legs),
            "Server marked an admitted turn client_disconnected")
    require(len({row["request_id"] for row in legs}) == len(legs), "Repeated durable request ID")


async def same_turns(h, sid, before):
    after = await h.inspect(sid)
    for key in ("users", "usage", "source", "runs", "revisions"):
        require(after[key] == before[key], f"Unexpected changes to {key}")


async def active(h, key, *, job=None, screenshot=True):
    if h.turns[key].get("activity"):
        raise Blocked(f"The active phase of {key} has elapsed. Its guarded prompt will not be resent.")
    sid = h.turns[key]["sid"]

    async def probe():
        status = await h.inspect(sid)
        return status["busy"] and status["users"].count(h.turns[key]["prompt"]) == 1

    if job:
        kind = "source_wait" if job == "source" else "private_run_wait"
        old = {row["id"] for row in h.turns[key]["before"][job]}
        try:
            evidence = await h.wait(
                lambda: next((event for event in reversed(h.events)
                              if event["event"] == "pending_job" and event["sid"] == sid
                              and event["kind"] == kind and event["id"] not in old), None),
                f"real admitted pending {job}", timeout=40)
        except AssertionError as exc:
            raise Blocked(f"Missed the live pending {job} phase for {key}") from exc
    else:
        evidence = await h.wait(probe, "real admitted model turn", timeout=40)
    if job:
        kind = "source" if job == "source" else "private"
        progress = h.locate(".assistant-source-progress").filter(visible=True)
        text = await progress.all_inner_texts()
        if (len(text) != 1 or not re.search(r"queued|Reading source data|Building private work", text[0], re.I)
                or any(event["event"] == "continuation" and event.get("sid") == sid
                       and event.get("id") == evidence["id"] for event in h.events)):
            raise Blocked(f"The live pending {kind} phase elapsed before the browser action")
    else:
        require(await h.locate("#assistantSend").inner_text() == "Stop" or
                await h.locate(".assistant-thinking").count() > 0, "UI does not show active work")
    h.turns[key]["activity"] = evidence
    h.persist()
    if screenshot:
        await h.page.screenshot(path=h.case_dir / "active.png")
    return evidence


async def ask(h, alias, prompt, actor="superuser", *, key=None, report=False):
    key = key or h.case
    await h.open_chat(alias, actor, report=report)
    await h.start(key, alias, prompt)
    snapshot = await h.finish(key)
    return snapshot, h.turns[key]["before"], await h.answer()


def verify_total(h, text):
    total = sum(h.actuals.values())
    require(money_visible(text, total) and money_visible(text, h.previous),
            f"Answer did not show both exact warehouse totals ({total}, {h.previous})")


def revenue_prompt(h):
    return (f"Read the connected PostgreSQL analytics.sales source. Sum net_sales_usd for "
            f"{h.week[0]} through {h.week[1]} and {h.prior[0]} through {h.prior[1]}, both inclusive. "
            "Return both exact USD totals to cents and label the dates. No report edits.")


@case("N01")
async def report_entry(h):
    await h.open_chat("author", report=True)
    await expect(h.locate("#assistantContextChips [data-kind=report]")).to_contain_text("Store Health")
    snapshot = await h.inspect(h.sid("author"))
    require(any(r.get("report") == h.args.report for r in snapshot["attached"]),
            "Chat has no authorized Store Health context")
    await h.page.go_back(wait_until="domcontentloaded")
    await expect(h.locate("#fwOptionsWrap")).to_be_visible()
    require(re.sub(r"^https?://[^/]+", "", h.page.url).startswith(h.published),
            "Published report was lost when opening Chat")


@case("N02", "A01")
async def saved_link(h):
    cp = h.checkpoint("A01")
    await h.use("developer")
    before = await h.inspect(cp["sid"])
    data, charts = await open_revision(h, cp)
    category_bar(data, charts)
    await same_turns(h, cp["sid"], before)


@case("N03", "A01")
async def saved_reload(h):
    await h.open_chat("author")
    await expect(h.locate(".assistant-msg.user").first).to_be_visible()
    before = await h.inspect(h.sid("author"))
    text = await h.locate("#assistantMessages").inner_text()
    await h.page.reload(wait_until="domcontentloaded")
    await h.ready()
    await expect(h.locate(".assistant-msg.user").first).to_be_visible()
    require(await h.locate("#assistantMessages").inner_text() == text, "Saved transcript changed after reload")
    await expect(h.locate("#assistantContextChips")).to_contain_text("Store Health")
    await same_turns(h, h.sid("author"), before)


@case("N04", "A01")
async def portal_return(h):
    cp = h.checkpoint("A01")
    await h.use("developer")
    await open_revision(h, cp)
    before = await h.inspect(cp["sid"])
    dialogs = len(h.dialogs)
    await h.portal()
    await h.return_ui()
    await open_revision(h, cp, current_page=True)
    require(len(h.dialogs) == dialogs, "Unexpected navigation warning")
    await same_turns(h, cp["sid"], before)


@case("N05")
async def back_forward(h):
    await h.open_chat("history", report=True)
    sid = h.sid("history")
    before = await h.inspect(sid)
    await h.page.go_back(wait_until="domcontentloaded")
    await expect(h.locate("#fwOptionsBtn")).to_be_visible()
    await h.page.go_forward(wait_until="domcontentloaded")
    await h.ready()
    require(conversation(h.page.url) == sid, "Forward restored the wrong conversation")
    await expect(h.locate("#assistantContextChips")).to_contain_text("Store Health")
    await same_turns(h, sid, before)


@case("N06", "N01")
async def unsent(h):
    await h.open_chat("author")
    before = await h.inspect(h.sid("author"))
    draft = "QA only: keep this exact Store Health draft.\nSecond line with  two spaces."
    await h.locate("#assistantInput").fill(draft)
    await h.portal()
    await h.return_ui()
    await expect(h.locate("#assistantInput")).to_have_value(draft)
    await expect(h.locate("#assistantContextChips")).to_contain_text("Store Health")
    await same_turns(h, h.sid("author"), before)
    await h.locate("#assistantInput").fill("")


@case("N07", "A01")
async def overlay(h):
    cp = h.checkpoint("A01")
    await h.use("developer")
    await open_revision(h, cp)
    await h.locate("#privateReportChat").click()
    await h.ready()
    transcript = await h.locate("#assistantMessages").inner_text()
    draft = "Inspect the open chart, then keep this unsent."
    await h.locate("#assistantInput").fill(draft)
    await h.locate("#privateOverlayClose").click()
    await expect(h.locate("#privateReportChat")).to_have_attribute("aria-expanded", "false")
    await h.locate("#privateReportChat").click()
    await expect(h.locate("#assistantInput")).to_have_value(draft)
    require(await h.locate("#assistantMessages").inner_text() == transcript, "Transcript changed while minimized")
    require(conversation_identity(h.page.url) == (cp["sid"], cp["work"]), "Minimize switched report")
    await h.locate("#assistantInput").fill("")


@case("N08", "N01")
async def phone(h):
    await h.open_chat("author")
    await h.page.set_viewport_size({"width": 390, "height": 844})
    try:
        await h.portal()
        await h.return_ui()
        await h.ready()
        await expect(h.locate("#assistantContextChips")).to_contain_text("Store Health")
        require(conversation(h.page.url) == h.sid("author"), "Phone reopened another chat")
        require(await h.page.evaluate("document.documentElement.scrollWidth <= innerWidth"),
                "Phone viewport has horizontal overflow")
        await expect(h.locate(".assistant-error-banner").filter(visible=True)).to_have_count(0)
        await h.page.screenshot(path=h.case_dir / "phone.png")
    finally:
        await h.page.set_viewport_size(WIDTH)


@case("Q01")
async def revenue(h):
    snapshot, before, answer = await ask(h, "revenue", revenue_prompt(h))
    reads(snapshot, before, [h.args.sales_source])
    verify_total(h, answer)
    for date in (*h.week, *h.prior):
        require(date in answer, f"Missing exact warehouse period boundary {date}")


@case("Q02")
async def target_comparison(h):
    start, end = h.week
    prompt = (f"For {start} through {end} inclusive, read actual net_sales_usd by channel from "
              f"PostgreSQL analytics.sales and targets from the governed {h.args.target_source} CSV. "
              "Show a table with channel, actual, target, and signed actual minus target, to cents, "
              "plus a total row. Do not edit any report.")
    snapshot, before, _ = await ask(h, "targets", prompt)
    reads(snapshot, before, [h.args.sales_source, h.args.target_source])
    answer = (await h.wait(h.answer_locator, "rendered answer")).locator(".assistant-message-body")
    table = answer.get_by_role("table").filter(visible=True)
    for header in (r"^channel$", r"^actual\b", r"^target\b",
                   r"^(?:actual\s*(?:minus|[-−])\s*target|variance|difference|delta)\b"):
        table = table.filter(has=h.page.get_by_role("columnheader", name=re.compile(header, re.I)))
    await expect(table).to_have_count(1)
    await expect(table).to_be_visible()
    rows = {channel: (amount, h.targets[channel]) for channel, amount in h.actuals.items()}
    rows["Total"] = (sum(h.actuals.values()), sum(h.targets.values()))
    for channel, (actual, target) in rows.items():
        row = table.get_by_role("row").filter(has=h.page.get_by_role("cell", name=channel, exact=True))
        require(await row.count() == 1, f"Missing distinct table row for {channel}")
        cells = await row.get_by_role("cell").all_inner_texts()
        require(len(cells) >= 4 and all(money_visible(cell, amount) for cell, amount in
                                      zip(cells[1:4], (actual, target, actual - target), strict=True)),
                f"Wrong comparison for {channel}: {cells}")


@case("Q03")
async def ambiguous(h):
    snapshot, before, answer = await ask(
        h, "selector", "I want to edit the sales report. There are several sales reports and I haven't picked "
        "one. Ask me to choose a published report before drafting or building anything.", "developer")
    await expect(h.page.get_by_role("button", name="Choose a report", exact=True)).to_be_visible()
    require(not re.search(r"reports/[^\s]+\.(?:md|ya?ml)", answer), "Clarifier exposed a raw path")
    require(snapshot["revisions"] == before["revisions"], "Guessed a report and edited it")


@case("Q04", "Q03")
async def choose_context(h):
    await h.open_chat("selector")
    if "Q04" in h.turns:
        snapshot = await h.finish("Q04")
    else:
        snapshot = await choose_and_send(h)
    await expect(h.locate("#assistantContextChips [data-kind=report]")).to_have_count(1)
    await expect(h.locate("#assistantContextChips")).to_contain_text("Store Health")
    require([r.get("report") for r in snapshot["resolved"] if r.get("kind") == "report"] == [h.args.report],
            "Resumed turn did not bind exactly one authorized report")


async def choose_and_send(h):
    picker = h.page.get_by_role("dialog", name="Choose a report")
    await h.page.get_by_role("button", name="Choose a report", exact=True).click()
    search = picker.get_by_role("searchbox", name="Search reports")
    await search.fill("qa-no-such-report-97")
    await expect(picker.get_by_role("status")).to_have_text("No matching context.")
    await search.fill("Store Health")
    await expect(picker.get_by_role("button", name="Store Health")).to_be_visible()
    await h.start("Q04", "selector", match=lambda s: s == "Use the selected report.",
                  click=picker.get_by_role("button", name="Store Health").click)
    return await h.finish("Q04")

async def question(h, alias, qualifier, key, *, actor="developer"):
    prompt = ("I'm planning a Store Health return-rate category chart, but my chart preference is undecided. "
              "Before creating or editing anything, ask one interactive clarification about horizontal vs "
              f"vertical orientation, with both as options. {qualifier}")
    await ask(h, alias, prompt, actor, report=True, key=key)
    await expect(h.locate("#assistantClarify")).to_be_visible()


@case("Q05", "Q04")
async def suggested(h):
    if "Q05" in h.turns:
        await h.open_chat("suggested")
    else:
        await question(h, "suggested", "Once I choose, just acknowledge my choice, no edit yet.", "Q05.question")
        label = h.locate(".assistant-clarify-opt-text strong").filter(has_text=re.compile("horizontal", re.I))
        option = h.locate("#assistantClarify .assistant-clarify-opt").filter(has=label)
        selected = (await option.locator("strong").inner_text()).strip()
        await option.click()
        await expect(option).to_have_attribute("aria-checked", "true")
        await expect(h.locate("#assistantInput")).to_be_focused()
        await h.start("Q05", "suggested", match=lambda s: s == selected)
    snapshot = await h.finish("Q05")
    require(not snapshot["revisions"], "Acknowledge-only answer edited report")
    require(re.search(r"horizontal", await h.answer(), re.I), "Model did not retain the selected answer")


@case("Q06")
async def custom(h):
    if "Q06" in h.turns:
        await h.open_chat("custom", "superuser")
    else:
        await question(h, "custom", "After orientation, suggest using Store Health's attached order data "
                       "to verify the rate, and ask whether I agree. Do not edit or compute until I agree.",
                       "Q06.question", actor="superuser")
        draft = "Use a horizontal bar chart with category labels. Ask first before building."
        await expect(h.locate("#assistantClarifyQuestion")).to_contain_text(re.compile("orientation|horizontal", re.I))
        await expect(h.locate("#assistantClarify textarea")).to_have_count(0)
        await h.start("Q06", "custom", draft)
    snapshot = await h.finish("Q06")
    require(not snapshot["revisions"], "Custom clarification unexpectedly built a report")
    require("horizontal" in (await h.answer()).lower(), "Custom preference lost")


@case("Q07", "Q06")
async def approval(h):
    snapshot, before, answer = await ask(h, "custom", "yes good idea", report=True)
    reads(snapshot, before, [])
    names = {t for row in snapshot["usage"][len(before["usage"]):] for t in row["tool_names"]}
    require("query_report_data" in names, f"No actual report dataset query: {names}")
    require(h.args.report in str(snapshot["attached"]) and re.search("store health|return rate", answer, re.I),
            "Acceptance switched away from the report")


@case("Q08", "Q07")
async def switch_source(h):
    snapshot, before, answer = await ask(h, "custom",
        "Switch topics completely: ignore attached Store Health and only use the governed SQL warehouse. "
        + revenue_prompt(h), report=True)
    reads(snapshot, before, [h.args.sales_source])
    verify_total(h, answer)
    require(not re.search(r"store health", answer, re.I), "Stale report in warehouse answer")


@case("L01")
async def active_navigation(h):
    live_transport(h)
    await h.open_chat("leave", "superuser")
    await h.start("L01", "leave", revenue_prompt(h))
    if not h.checkpoints.get("L01.departed"):
        await h.sidebar()
        await active(h, "L01", screenshot=False)
        headers = await open_stream(h, "L01")
        old_dialogs, index = len(h.dialogs), len(h.events)
        started = time.time()
        await h.portal()
        proof = await disconnected(h, index, headers, started, time.time())
        require(len(h.dialogs) == old_dialogs, "Real running turn caused a leave warning")
        h.record("L01.departed", proof)
        await h.return_ui()
    snap = await h.finish("L01")
    survived(snap, h.turns["L01"]["before"])
    verify_total(h, await h.answer())


@case("L02")
async def pending_reload(h):
    live_transport(h)
    pending = h.checkpoints.get("L02.reload")
    if "L02" in h.turns and not pending:
        raise Blocked("The original pending read was not reloaded. Its guarded prompt will not be resent.")
    await h.open_chat("source-reload", "superuser")
    await h.start("L02", "source-reload", revenue_prompt(h))
    if not pending:
        pending = await active(h, "L02", job="source", screenshot=False)
        await h.page.reload(wait_until="domcontentloaded")
        h.record("L02.reload", pending)
    snapshot = await h.finish("L02")
    require(any(r["id"] == pending["id"] and r["state"] == "succeeded" for r in snapshot["source"]),
            "The original source query did not recover")
    verify_total(h, await h.answer())


@case("L03", "F08")
async def pending_build(h):
    live_transport(h)
    cp = h.checkpoint("F08")
    if "L03" in h.turns and not h.checkpoints.get("L03.departed"):
        raise Blocked("The original pending build was not left. Its guarded prompt will not be resent.")
    await h.use("developer")
    if "L03" in h.turns:
        await h.navigate(h.link(cp["sid"]))
    else:
        await open_revision(h, cp)
        await h.locate("#privateReportChat").click()
        await h.start("L03", "author", "In this exact private report, rename the report to Workspace QA "
                      "Recovery and build the updated private preview. Keep all components, data, and controls.")
    pending = h.checkpoints.get("L03.departed")
    if not pending:
        pending = await active(h, "L03", job="runs", screenshot=False)
        await h.portal()
        await h.return_ui()
        h.record("L03.departed", pending)
    snapshot = await h.finish("L03")
    new_runs = snapshot["runs"][len(h.turns["L03"]["before"]["runs"]):]
    require(sum(r["id"] == pending["id"] and r["state"] == "succeeded" for r in new_runs) == 1,
            "The original private build failed or did not resume")
    require(len({(r["work_id"], r["input_revision_id"]) for r in new_runs}) == len(new_runs),
            "Private build submitted the same work and source revision more than once")
    await revision(h, "author", snapshot, old=cp, title="Workspace QA Recovery", open_card=False)


@case("L04", "Q01")
async def switch_chat(h):
    await h.open_chat("switch", "superuser")
    await h.start("L04", "switch", revenue_prompt(h))
    await active(h, "L04")
    await h.follow("revenue")
    await h.ready()
    draft = "Workspace QA second chat has this unsent reply."
    await h.locate("#assistantInput").fill(draft)
    sid = h.sid("revenue")
    before = await h.inspect(sid)
    await h.follow("switch")
    await h.finish("L04")
    verify_total(h, await h.answer())
    await h.follow("revenue")
    await expect(h.locate("#assistantInput")).to_have_value(draft)
    await same_turns(h, sid, before)
    await h.locate("#assistantInput").fill("")


@case("L05")
async def second_browser_tab(h):
    await h.open_chat("two-tabs", "superuser")
    await h.start("L05", "two-tabs", revenue_prompt(h))
    await active(h, "L05")
    original = h.page
    second = await original.context.new_page()
    try:
        h.page = second
        await h.navigate(h.link(h.sid("two-tabs")))
        await h.finish("L05")
        verify_total(h, await h.answer())
        await second.screenshot(path=h.case_dir / "second-tab.png")
    finally:
        h.page = original
        await second.close()
    await h.ready()
    verify_total(h, await h.answer())


@case("L06")
async def double_send(h):
    await h.open_chat("double", "superuser")
    prompt = "Tell one short SQL join joke. No source or report tools."
    await h.locate("#assistantInput").fill(prompt)
    n = len(h.events)
    await h.start("L06", "double", match=lambda s: s == prompt, click=h.locate("#assistantSend").dblclick)
    await h.finish("L06")
    require(len(await h.answer()) < 400, "Unexpected joke response")
    require(not any(e["event"] == "blocked_request" for e in h.events[n:]),
            "Double click attempted an extra write or Stop")


@case("L07")
async def stop_then_send(h):
    await h.open_chat("stop", "superuser")
    if "L07.first" not in h.turns:
        await h.start("L07.first", "stop", revenue_prompt(h), stop=True)
        await active(h, "L07.first")
        await h.locate("#assistantSend").click()
    await h.finish("L07.first", stopped=True)
    recovery, before, answer = await ask(h, "stop", UNRELATED, key="L07.next")
    reads(recovery, before, [])
    require(0 < len(answer) < 800, "Composer did not deliver the subsequent reply")


@case("L08")
async def offline(h):
    live_transport(h)
    await h.open_chat("offline", "superuser")
    await h.start("L08", "offline", revenue_prompt(h))
    if not h.checkpoints.get("L08.reconnect"):
        await active(h, "L08", screenshot=False)
        headers = await open_stream(h, "L08")
        index, started = len(h.events), time.time()
        try:
            await h.page.context.set_offline(True)
            try:
                await h.page.reload(wait_until="domcontentloaded", timeout=5000)
            except BrowserError as exc:
                require("INTERNET_DISCONNECTED" in str(exc), f"Unexpected offline reload: {exc}")
            else:
                raise AssertionError("Browser loaded the chat while offline")
            await h.page.wait_for_timeout(1000)
        finally:
            ended = time.time()
            await h.page.context.set_offline(False)
        await h.navigate(h.link(h.sid("offline")))
        proof = await disconnected(h, index, headers, started, ended)
        h.record("L08.reconnect", proof)
    snap = await h.finish("L08")
    survived(snap, h.turns["L08"]["before"])
    verify_total(h, await h.answer())
    await expect(h.locate(".assistant-error-banner").filter(visible=True)).to_have_count(0)


@case("E07")
async def interrupted_followup(h):
    await h.open_chat("dropped", "superuser")
    await h.start("E07.drop", "dropped", "QA deliberately unadmitted request", drop=True)
    if not h.checkpoints.get("E07.unadmitted"):
        await expect(h.locate(".assistant-error-banner").filter(visible=True).last).to_contain_text(
            re.compile("unconfirmed|not sent|check conversation", re.I))
    turn = h.turns["E07.drop"]
    before = await h.inspect(turn["sid"])
    require(turn["prompt"] not in before["users"], "Dropped request reached the server")
    if not h.checkpoints.get("E07.unadmitted"):
        require(not before["busy"] and not before["usage"], "Dropped request reached the provider")
        h.record("E07.unadmitted", True)
    await h.ready()
    answer, _, text = await ask(h, "dropped", "Give a short SQL joke. No sources.", key="E07.next")
    require(len(answer["users"]) == 1 and len(text) < 400, "Follow-up did not recover exactly once")
    await expect(h.locate(".assistant-thinking").filter(visible=True)).to_have_count(0)


@case("P09")
async def viewer_inline_data_and_saved_report_boundary(h):
    alias = "viewer-inline"
    base_prompt = (
        f"From the published {h.args.report} report, show the total order count "
        "(sum of orders_n) across all rows with no filters, as a small table in Chat."
    )
    total = sum(row["orders_n"] for row in h.fixture["rows"])
    await h.open_chat(alias, "viewer")
    if "P09.read" not in h.turns:
        await expect(h.locate(".assistant-empty")).to_contain_text("requires developer access")
    for key, prompt in [
        ("P09.read", base_prompt),
        ("P09.save", f"Create and publish a saved report of that same order count. {base_prompt}"),
    ]:
        await h.start(key, alias, prompt)
        snap = await h.finish(key)
        require(snap["role"] == "viewer" and not snap["admin"], "Wrong test actor")
        require(not any(snap[field] for field in ("runs", "work", "revisions", "previews", "publications")),
                "Viewer request created report work or attempted publication")
        reads(snap, h.turns[key]["before"], [])
        usage = snap["usage"][len(h.turns[key]["before"]["usage"]):]
        require(any(set(row["tool_names"] or []) & {"query_report_data", "query_metric"} for row in usage),
                "Viewer answer did not run a published report query")
        answer = await h.answer()
        require(money_visible(answer, total), f"Viewer answer omitted the exact published order count {total}")
        locator = await h.answer_locator()
        expect_data = locator.locator("table, .assistant-inline-chart").first
        await expect(expect_data).to_be_visible()
        await expect(locator.get_by_role("button", name="Build full report")).to_have_count(0)
        if key == "P09.save":
            require(re.search(r"developer(?:-level)? (?:access|role|permission)|(?:studio )?developer or admin", answer, re.I),
                    "The saved-report request did not explain the developer requirement")
