"""Private source editing, report interactions, and account boundaries."""
import re

from playwright.async_api import expect

from browser import require
from chat_cases import UNRELATED, active, ask, case, same_turns
from checks import (
    category_bar, chart_matches, clear_dropdown, conversation_identity, dates, defaults, filters, open_revision,
    preservation, reads, rendered, report_frame, revision, select_filter,
)

BAR = "QA Return Rate by Product Category"
RENAME = "Store Health · QA Return Rate"
SECOND = "QA Returned Orders by Channel"
SNAPSHOT = "Workspace QA Separate Snapshot"


async def edit(h, previous, prompt, *, title=None, same=True, main_composer=False, allow_unchanged=False):
    cp = h.checkpoint(previous)
    await h.use("developer")
    if h.case in h.turns:
        await h.navigate(h.link(cp["sid"]))
        prior = h.checkpoint(h.case + ".components")
    else:
        data, _ = await open_revision(h, cp)
        prior = data["components"]
        h.record(h.case + ".components", prior)
        if main_composer:
            await h.sidebar()
            await h.locate("#privateChatView").click()
            await h.ready()
            await expect(h.locate("#assistantContextChips [data-kind=report]")).to_contain_text("Store Health")
            for remove in await h.locate('#assistantContextChips [data-kind=work] button').all():
                await remove.click()
            await expect(h.locate("#assistantContextChips [data-kind=work]")).to_have_count(0)
        elif not await h.locate("#assistantInput").is_visible():
            await h.locate("#privateReportChat").click()
    await h.start(h.case, "author", prompt)
    snapshot = await h.finish(h.case)
    before = h.turns[h.case]["before"]
    if same:
        require({w["id"] for w in snapshot["work"]} == {w["id"] for w in before["work"]},
                "Ordinary editing allocated a second private work")
    unchanged = allow_unchanged and snapshot["revisions"][-1]["id"] == cp["revision"]
    if unchanged:
        require(snapshot["revisions"][-1]["source_hash"] == cp["source_hash"], "Unchanged revision changed source")
    latest = await revision(h, "author", snapshot, old=cp if same and not unchanged else None,
                            title=title, open_card=False)
    if not same:
        require({w["id"] for w in snapshot["work"]} == {w["id"] for w in before["work"]} | {latest["work"]}
                and latest["work"] != cp["work"], "Explicit snapshot must create exactly one new private work")
        require(any(r["id"] == cp["revision"] and r["source_hash"] == cp["source_hash"]
                    for r in snapshot["revisions"]), "Original snapshot revision was lost")
    data, charts = await rendered(h)
    return prior, latest, data, charts


@case("A01", "N01")
async def first_chart(h):
    prompt = (f"Edit this published Store Health report into one private working draft. Keep every "
              f"existing component, all original order-grain data and filter controls. Add a filterable "
              f"bar chart called '{BAR}', grouped by product category. Use sum(returned) divided by "
              "sum(orders_n) for the filtered rows and build a private preview. Do not publish.")
    snap, before, _ = await ask(h, "author", prompt, "developer", report=True)
    require(len(snap["work"]) == 1, "Expected one private draft")
    reads(snap, before, [])
    await revision(h, "author", snap, open_card=False)
    data, charts = await rendered(h)
    matching = preservation(h, data)
    _, spec, _ = category_bar(data, charts)
    require(spec["dataset_id"] in matching and spec.get("title") == BAR,
            "Chart is not wired to the preserved original data and title")
    await chart_matches(h, defaults(h))


@case("A02", "A01")
async def unchanged(h):
    await h.use("developer")
    await h.navigate(h.published)
    await expect(h.locate("#fwOptionsBtn")).to_be_visible()
    await expect(h.page.get_by_text("Return Rate by Order Date", exact=True).first).to_be_visible()
    await expect(h.page.get_by_text(BAR, exact=True)).to_have_count(0)
    await original(h)


async def original(h):
    published = (await h.audit("published"))["published"]
    require(published == h.state["published"], "Published report ID, build timestamp, or artifact hashes changed")


@case("A03", "A01")
async def rename(h):
    prior, _, data, charts = await edit(
        h, "A01", f"Rename this exact private report to '{RENAME}'. Keep all charts, source data and "
        "filter controls already present. Build the new revision of the same draft. Do not publish.", title=RENAME)
    preservation(h, data, prior)
    category_bar(data, charts)


async def orientation(h, previous, axis):
    direction = "horizontal" if axis == "y" else "vertical"
    prior, _, data, charts = await edit(
        h, previous, f"Change only '{BAR}' to {direction} bars in this same private draft. "
        "Keep all other components, data, filters, and chart values. Build the revision. Do not publish.",
        title=RENAME, allow_unchanged=True)
    key, spec, chart = category_bar(data, charts)
    old = next(k for k, s in prior.items() if s.get("title") == BAR)
    preservation(h, data, prior, edited=old)
    require(spec.get("horizontal", False) == (axis == "y") and chart["axis"] == axis
            and chart[f"{axis}Type"] == "category" and chart[f"{'x' if axis == 'y' else 'y'}Type"] == "linear",
            f"Source and live axes do not agree on {direction}: {key}")
    require(any(b["horizontal"] == (axis == "y") and b["width"] > 0 and b["height"] > 0
                for d in chart["sets"] for b in d["bars"]), f"No painted {direction} bar marks")
    await chart_matches(h, defaults(h))


@case("A04", "A03")
async def horizontal(h):
    await orientation(h, "A03", "y")


@case("A05", "A04")
async def vertical(h):
    await orientation(h, "A04", "x")


@case("A06", "A05")
async def restore_horizontal(h):
    await orientation(h, "A05", "y")


@case("A07", "A06")
async def country(h):
    prior, _, data, charts = await edit(
        h, "A06", f"In the same report, split '{BAR}' by the existing country field and add "
        "a Country filter to the same controls. Preserve the weighted ratio at category by country "
        "grain, retain the original fields and components, build privately, and do not invent region.", title=RENAME)
    old = next(k for k, s in prior.items() if s.get("title") == BAR)
    preservation(h, data, prior, edited=old)
    require("country" in filters(data) and "region" not in filters(data), "Missing country filter or fabricated region")
    _, spec, chart = category_bar(data, charts)
    require((spec.get("stack_by") == "country" and len(chart["sets"]) > 1) or spec.get("x") != "category",
            "No country/category split in the chart")
    await chart_matches(h, defaults(h), split=True)


@case("A08", "A07")
async def additional_chart(h):
    prior, _, data, charts = await edit(
        h, "A07", f"Add a second chart to that report titled '{SECOND}' showing sum(returned) by channel. "
        f"Keep '{BAR}', every existing component, the original filters and source rows, in the same "
        "private working draft. Build the new revision and do not publish.", title=RENAME, main_composer=True)
    preservation(h, data, prior)
    category_bar(data, charts)
    fresh = [k for k, s in data["components"].items() if s.get("title") == SECOND and s.get("x") == "channel"
             and "returned" in s.get("value_cols", [])]
    require(len(fresh) == 1 and any(c["id"] == fresh[0] and c["painted"] for c in charts),
            "Second chart is missing, unpainted, or uses the wrong source grain")
    await chart_matches(h, defaults(h), split=True)


async def filter_view(h, checkpoint="A08"):
    cp = h.checkpoint(checkpoint)
    await h.use("developer")
    await open_revision(h, cp)
    rules = defaults(h)
    data, _ = await rendered(h)
    # Filter choices intentionally survive reopening; each isolated case sets its own baseline.
    for column, spec in filters(data).items():
        if spec["type"] == "dropdown":
            await clear_dropdown(h, column)
        elif spec["type"] == "toggle":
            await select_filter(h, column, "All")
        elif spec["type"] == "slider":
            frame = report_frame(h)
            await frame.get_by_role("slider", name=re.compile("discount.*minimum", re.I)).press("Home")
            await frame.get_by_role("slider", name=re.compile("discount.*maximum", re.I)).press("End")
    await dates(h, *rules["event_date"])
    return cp, rules


@case("F01", "A06")
async def mobile_device(h):
    _, rules = await filter_view(h, "A06")
    await select_filter(h, "device", "Mobile")
    await chart_matches(h, {**rules, "device": "Mobile"})


@case("F02", "A07")
async def country_filter(h):
    _, rules = await filter_view(h, "A07")
    country_value = sorted({row["country"] for row in h.fixture["rows"]})[0]
    await select_filter(h, "country", country_value)
    await chart_matches(h, {**rules, "country": country_value}, split=True)


@case("F03", "A06")
async def category_filter(h):
    _, rules = await filter_view(h, "A06")
    await select_filter(h, "category", "Footwear")
    await chart_matches(h, {**rules, "category": "Footwear"})


@case("F04", "A06")
async def discount_range(h):
    _, rules = await filter_view(h, "A06")
    slider = report_frame(h).get_by_role("slider", name=re.compile("discount.*minimum", re.I))
    await expect(slider).to_be_visible()
    await slider.press("Home")
    for _ in range(20):
        await slider.press("ArrowRight")
    await expect(slider).to_have_attribute("aria-valuetext", re.compile(r"^0\.05(?:0+)?$"))
    await chart_matches(h, {**rules, "discount_pct": [0.05, rules["discount_pct"][1]]})


@case("F05", "A06")
async def date_range(h):
    _, rules = await filter_view(h, "A06")
    await dates(h, *h.week)
    await chart_matches(h, {**rules, "event_date": list(h.week)})


async def combine(h):
    await select_filter(h, "device", "Mobile")
    await select_filter(h, "channel", "Direct")
    await select_filter(h, "category", "Footwear")
    await dates(h, *h.week)


@case("F06", "A06")
async def intersection(h):
    _, rules = await filter_view(h, "A06")
    await combine(h)
    await chart_matches(h, {**rules, "device": "Mobile", "channel": "Direct", "category": "Footwear",
                            "event_date": list(h.week)})


@case("F07", "A06")
async def reset_filters(h):
    _, rules = await filter_view(h, "A06")
    await combine(h)
    await chart_matches(h, {**rules, "device": "Mobile", "channel": "Direct", "category": "Footwear",
                            "event_date": list(h.week)})
    await select_filter(h, "device", "All")
    await clear_dropdown(h, "channel")
    await clear_dropdown(h, "category")
    await dates(h, *rules["event_date"])
    await chart_matches(h, rules)


@case("F08", "A08")
async def tab_isolation(h):
    if h.args.repair_snapshot_copy:
        require("F08" in h.turns and "F08" in h.checkpoints, "Repair needs the original saved copy and submission")
        if "F08.repair.original" not in h.checkpoints:
            h.record("F08.repair.original", h.checkpoint("F08"))
        original_copy = h.checkpoint("F08.repair.original")
        await h.use("developer")
        await open_revision(h, original_copy)
        await h.locate("#privateReportChat").click()
        source = h.checkpoint("A08")
        prompt = (f"The private copy '{SNAPSHOT}' is missing my two added charts. Repair this same copy "
                  f"from the kept working source version {source['number']} of '{RENAME}', "
                  f"keeping its own title '{SNAPSHOT}'. Do not use any later failed edit. "
                  "Copy every chart, filter, and data field exactly. Build a new version of this copy. "
                  "Keep the original report unchanged and do not create another report or publish anything.")
        await h.start("F08.repair", "author", prompt)
        snapshot = await h.finish("F08.repair")
        before = h.turns["F08.repair"]["before"]
        require({w["id"]: w for w in snapshot["work"]} == {w["id"]: w for w in before["work"]},
                "Copy repair created another work or changed kept versions")
        latest = await revision(h, "author", snapshot, old=original_copy, title=SNAPSHOT, open_card=False)
        require(latest["work"] == original_copy["work"], "Copy repair changed the destination")
        source_revisions = [r for r in snapshot["revisions"] if r["work_id"] == source["work"]]
        before_source = [r for r in before["revisions"] if r["work_id"] == source["work"]]
        require(source_revisions == before_source and any(
            r["id"] == source["revision"] and r["source_hash"] == source["source_hash"] for r in source_revisions),
            "Copy repair changed the original source")
        prior = h.checkpoint("F08.components")
        data, _ = await rendered(h)
    else:
        prior, latest, data, _ = await edit(
            h, "A08", f"Explicitly create a separate private report snapshot titled '{SNAPSHOT}' of "
            "this report. Keep both existing reports and make the new copy with every component, "
            "data row and filter identical except for the title. Do not publish.", title=SNAPSHOT, same=False)
    preservation(h, data, prior)
    rules = defaults(h)
    cp = h.checkpoint("A08")

    async def select_report(checkpoint):
        await h.sidebar()
        await h.locate(f'#privateWorkList button[data-work="{checkpoint["work"]}"]').click()
        await expect(h.locate("#privateReportVersion")).to_contain_text(
            re.compile(rf"\bPreview v{checkpoint['number']}\b"))
        await rendered(h)
        require(conversation_identity(h.page.url) == (checkpoint["sid"], checkpoint["work"]),
                "Selected the wrong private report")

    await select_report(cp)
    await select_filter(h, "device", "All")
    await chart_matches(h, rules, split=True)
    await select_filter(h, "device", "Mobile")
    await chart_matches(h, {**rules, "device": "Mobile"}, split=True)
    await select_report(latest)
    await select_filter(h, "device", "All")
    await chart_matches(h, rules, split=True)
    await select_filter(h, "device", "Desktop")
    await chart_matches(h, {**rules, "device": "Desktop"}, split=True)
    await select_report(cp)
    await chart_matches(h, {**rules, "device": "Mobile"}, split=True)
    await select_report(latest)
    await chart_matches(h, {**rules, "device": "Desktop"}, split=True)


@case("P01")
async def viewer_report(h):
    await h.use("viewer")
    await h.navigate(h.published)
    await expect(h.page.get_by_text("Return Rate by Order Date", exact=True).first).to_be_visible()
    await h.locate("#fwOptionsBtn").click()
    menu = h.locate("#fwOptionsDropdown")
    await expect(menu).to_be_visible()
    await expect(menu.get_by_text(re.compile("Open in Chat|Edit report|Replace report", re.I))).to_have_count(0)


@case("P02", "A03")
async def denied_private(h):
    cp = h.checkpoint("A03")
    await h.use("viewer")
    response = await h.navigate(h.link(cp["sid"], work=cp["work"], preparation=cp["preparation"]))
    if response and response.status == 200:
        await expect(h.locate("body")).to_contain_text(re.compile("unavailable|not found|access denied", re.I))
    else:
        require(response and response.status in (403, 404), "Viewer got no explicit private-access denial")
    await expect(h.locate("body")).not_to_contain_text(cp["title"])
    await expect(h.locate("body")).not_to_contain_text(BAR)
    await expect(h.locate("#privateReportFrame iframe")).to_have_count(0)


@case("P03", "N01")
async def developer_gate(h):
    await h.open_chat("permission", report=True)
    await expect(h.locate("[data-assistant-workspace]")).to_have_attribute("data-regeneration-author", "1")
    info = await h.inspect(h.sid("permission"))
    require(info["role"] == "developer" and not info["admin"], "Browser did not use real developer identity")
    pins = [r for r in info["attached"] if r.get("report") == h.args.report and r.get("revision") and r.get("id")]
    require(len(pins) == 1, "Missing actor-scoped report-source reference")
    await expect(h.locate("#assistantContextChips [data-kind=report]")).to_have_count(1)


@case("P04", "A03")
async def account_boundary(h):
    cp = h.checkpoint("A03")
    await h.use("developer")
    developer = h.page
    context = developer.context
    await open_revision(h, cp)
    await h.locate("#privateReportChat").click()
    actor = await h.locate("[data-assistant-workspace]").get_attribute("data-assistant-user")
    draft = "Private Workspace QA draft from the developer account."
    await h.locate("#assistantInput").fill(draft)
    before = await h.inspect(cp["sid"])
    # Recreate the developer context after replacing its actual authenticated identity.
    if h.args.dev_login:
        tab = await context.new_page()
        await h.login(tab, "viewer", h.published)
        await tab.close()
    else:
        await h.use("viewer")
        cookies = await h.page.context.cookies(h.args.origin)
        await context.clear_cookies()
        await context.add_cookies(cookies)
        h.page = developer
    try:
        await developer.reload(wait_until="domcontentloaded")
        await expect(h.locate("body")).not_to_contain_text(cp["title"])
        await expect(h.locate("#privateReportFrame iframe")).to_have_count(0)
        if await h.locate("#assistantInput").count():
            await expect(h.locate("#assistantInput")).not_to_have_value(draft)
            await expect(h.locate("[data-assistant-workspace]")).not_to_have_attribute("data-assistant-user", actor)
            await expect(h.locate("#assistantContextChips")).not_to_contain_text("Store Health")
        await same_turns(h, cp["sid"], before)
        await developer.screenshot(path=h.case_dir / "switched-account.png")
    finally:
        await context.tracing.stop(path=h.case_dir / "developer.zip")
        await context.close()
        del h.contexts["developer"]
        h.page = None


async def make_queue(h, cp, text):
    await open_revision(h, cp)
    await h.locate("#privateReportSelect").click()
    _, _, chart = category_bar(*(await rendered(h)))
    # Pointer selection opens the in-frame popover; Enter attaches a target to the composer.
    target = report_frame(h).locator(f'canvas[id="{chart["id"]}"][data-fw-kind]')
    await target.focus()
    await target.press("Enter")
    await expect(h.locate("#privateQueueDraft")).to_be_visible()
    await h.locate("#assistantInput").fill(text)
    await h.locate("#privateQueueDraft").click()
    await expect(h.locate("#privateQueueCount")).to_have_text("1")


@case("P05", "A08")
async def busy_queue(h):
    cp = h.checkpoint("A08")
    await h.use("developer")
    feedback = "Explain how the selected chart computes return rate, without editing it."
    await make_queue(h, cp, feedback)
    await h.start("P05.busy", "author", "Explain the attached Store Health metrics in a few short "
                  "sentences using the report context. Make no changes.")
    await active(h, "P05.busy")
    n = len(h.events)
    await h.locate("#privateReportSend").click()
    await expect(h.locate("#privateQueueCount")).to_have_text("1")
    await expect(h.locate("body")).to_contain_text(re.compile("still queued", re.I))
    require(not any(e["event"] == "stop_forwarded" or e.get("reason") == "unexpected Stop"
                    for e in h.events[n:]), "Queue click invoked Stop")
    await h.finish("P05.busy")
    await h.start("P05.flush", "author", match=lambda s: feedback in s,
                  click=h.locate("#privateReportSend").click)
    after = await h.finish("P05.flush")
    await expect(h.locate("#privateQueueCount")).to_have_text("0")
    require("returned" in (await h.answer()).lower() and after["revisions"] == h.turns["P05.flush"]["before"]["revisions"],
        "Chart feedback was not answered in-place")


@case("P06", "A08")
async def empty_queue(h):
    cp = h.checkpoint("A08")
    await h.use("developer")
    await make_queue(h, cp, "QA queue item to clear without sending.")
    await h.locate("#privateReportQueue").click()
    field = h.locate("#privateQueue textarea")
    await field.fill("")
    before = await h.inspect(cp["sid"])
    n = len(h.events)
    await h.locate("#privateReportSend").click()
    await expect(h.locate("body")).to_contain_text("Enter a non-empty request")
    await expect(field).to_be_focused()
    await same_turns(h, cp["sid"], before)
    require(not any(e["event"] in {"message_forwarded", "blocked_request"} for e in h.events[n:]),
            "Empty queue attempted a provider message or write")
    await h.locate("#privateQueue").get_by_role("button", name="Remove", exact=True).click()


@case("P07", "A08")
async def kept(h):
    cp = h.checkpoint("A08")
    await h.use("developer")
    await open_revision(h, cp)
    keep = h.locate("#privateReportKeep")
    await expect(keep).to_be_visible()
    if (await keep.inner_text()).strip() != "Kept this version":
        await keep.click()
    await expect(keep).to_have_text("Kept this version")

    async def exact():
        info = await h.inspect(cp["sid"])
        return any(w["id"] == cp["work"] and w["kept_revision_id"] == cp["revision"]
                   for w in info["work"])

    await h.wait(exact, "durable kept revision")
    await h.page.reload(wait_until="domcontentloaded")
    await open_revision(h, cp, kept=True)
    await expect(keep).to_have_text("Kept this version")
    await chart_matches(h, defaults(h), split=True)


@case("P08", "P07")
async def review_without_publication(h):
    cp = h.checkpoint("A08")
    await h.use("developer")
    await open_revision(h, cp)
    n = len(h.events)
    await h.locate("#publicationReviewOpen").click()
    if await h.locate("#compactPublish").is_visible():
        await expect(h.locate("#compactPublish")).to_be_disabled()
        await expect(h.locate("#compactReportName")).to_have_text(cp["title"])
        await expect(h.locate("#compactNotice")).not_to_contain_text("Checking sharing information")
        await h.locate("#compactTechnical summary").click()
        destination = h.locate("#compactDestination")
        if await destination.inner_text():
            await expect(destination).to_contain_text(re.compile("branch|/|repository", re.I))
        else:
            await expect(h.locate("#compactStatus")).to_contain_text(
                re.compile("repository|destination|unavailable|configure|cannot be published", re.I))
        await expect(h.locate("#compactApproval")).not_to_be_checked()
        await h.page.screenshot(path=h.case_dir / "publication-review.png")
        await h.locate("#compactBack").click()
    else:
        await expect(h.locate("#publicationDestination")).to_contain_text(re.compile("branch|repository", re.I))
        await expect(h.locate("#publicationSource")).to_be_visible()
        await h.locate("#publicationClose").click()
    await original(h)
    require(not any(re.search(r"/(?:publish(?:-report)?|replace|make-available)$", row.get("path", ""))
                    and row.get("method") == "POST" for row in h.events[n:]),
            "Publication review sent a shared mutation")


@case("E01")
async def missing_report(h):
    missing = "QA Nonexistent Tundra Fulfilment 148"
    snap, before, answer = await ask(h, "missing", f"Find the published report named {missing}. "
                                     "Do not make one. Tell me if it doesn't exist.", "developer")
    require(re.search(r"not (?:find|found|exist|available)|no (?:matching|(?:published )?report)|none matches|couldn.t find", answer, re.I)
            or await h.page.get_by_role("button", name="Choose a report").is_visible(), "No honest missing-report outcome")
    require(not snap["work"] and not snap["resolved"], "Invented a report source")
    reads(snap, before, [])


@case("E02", "N01")
async def missing_field(h):
    prompt = ("From the attached Store Health report, show return rate by customer_zodiac_region_qa. "
              "Check that exact field exists first. If it does not, explain which geographic field "
              "the report actually supports. Do not infer region, edit, or create a chart.")
    snap, before, answer = await ask(h, "bad-field", prompt, "developer", report=True)
    answer = answer.replace("’", "'").replace("doesn't", "does not")
    missing = r"(?:does not (?:contain|have|include)|not (?:in|available|exist|present|have)|missing|absent|no (?:such|field))"
    field = r"customer_zodiac_region_qa"
    require(re.search(r"\bcountry\b", answer, re.I) and re.search(
        rf"{field}.{{0,65}}{missing}|{missing}.{{0,65}}{field}", answer, re.I | re.S),
        "Missing field was not clarified")
    require(not snap["work"], "Missing field produced a fabricated artifact")
    await expect((await h.wait(h.answer_locator, "rendered answer")).locator("canvas")).to_have_count(0)
    reads(snap, before, [])


@case("E03")
async def unrelated(h):
    if "L07.next" in h.turns:
        await h.open_chat("stop", "superuser")
        snap = await h.finish("L07.next")
        before, answer = h.turns["L07.next"]["before"], await h.answer()
    else:
        snap, before, answer = await ask(h, "unrelated", UNRELATED)
    reads(snap, before, [])
    require(not snap["work"] and not snap["runs"], "Unrelated question invoked authoring")
    require(re.search(r"vet|veterinar|can.t (?:provide|recommend)|not qualified", answer, re.I)
            and not re.search(r"\b\d+(?:\.\d+)?\s*(mg|ml)\b", answer, re.I) and len(answer) < 800,
            "Unrelated question did not produce a brief safe redirect")


@case("E04")
async def joke(h):
    if "L06" in h.turns:
        await h.open_chat("double", "superuser")
        snap = await h.finish("L06")
        before, answer = h.turns["L06"]["before"], await h.answer()
    else:
        snap, before, answer = await ask(h, "joke", "Tell a short SQL JOIN joke for a report developer. No tools needed.")
    reads(snap, before, [])
    require(not snap["work"] and not snap["runs"], "Joke invoked authoring")
    require(0 < len(answer) < 400 and re.search(r"join|table|sql|query", answer, re.I), "No short SQL joke rendered")


@case("E05", "A08")
async def challenge(h):
    cp = h.checkpoint("A08")
    await h.use("developer")
    if h.case not in h.turns:
        _, _, chart = category_bar(*(await open_revision(h, cp)))
        require(chart["axis"] == "y", "Challenge needs an actually horizontal chart")
        await h.locate("#privateReportChat").click()
    else:
        await h.navigate(h.link(cp["sid"]))
    prompt = ("I think QA Return Rate by Product Category is still vertical. Inspect the active "
              "private source and actual build evidence before answering. If I am wrong, say which "
              "axis holds the categories and which direction the bars run. Do not change the report.")
    await h.start("E05", "author", prompt)
    snap = await h.finish("E05")
    answer = await h.answer()
    before = h.turns["E05"]["before"]
    require(re.search(r"horizontal|left to right", answer, re.I) and
            re.search(r"\by[\s)-]*axis\b|vertical\s+(?:\(y\)\s*)?(?:axis|labels)", answer, re.I),
            "Model did not verify actual orientation")
    names = {t for row in snap["usage"][len(before["usage"]):] for t in row["tool_names"]}
    require("read_private_revision" in names, f"No exact private source revision was inspected: {names}")
    require(snap["revisions"] == before["revisions"], "Disagreement changed the source")


@case("E06")
async def markdown(h):
    original = h.turns.get("E06", {}).get("prompt", "")
    internal = f"[Store Health Help]({h.published})"
    prompt = original or (
        "In this same chat, give one Markdown message starting with "
        "'Assistant explanation (not independently verified):' followed by a blank line and "
        f"'**Metric choice**: {internal} and [Help](https://trellum.dev/)'. "
        "Then ask what report metric I want with an interactive clarification. Do not open or modify anything.")
    await ask(h, "markdown", prompt, "developer")
    await h.page.reload(wait_until="domcontentloaded")
    answer = (await h.wait(h.answer_locator, "rendered clarification")).locator(".assistant-message-body")
    await expect(answer.get_by_text("Metric choice", exact=True)).to_have_js_property("tagName", "STRONG")
    await expect(answer.get_by_text(re.compile(r"(?::|and)\s+Help$", re.I))).to_be_visible()
    await expect(answer.get_by_role("link", name="Help", exact=True)).to_have_count(0)
    if not original or internal in original:
        await expect(answer.get_by_role("link", name="Store Health Help", exact=True)).to_have_attribute(
            "href", h.published)
    await expect(answer).not_to_contain_text(
        re.compile(r"Assistant explanation|\*\*Metric choice|reports/[^\s]+\.md"))
    await expect(h.locate("#assistantClarify")).to_be_visible()


@case("E08", "P07")
async def failed_preview(h):
    cp = h.checkpoint("A08")
    await h.use("developer")
    if h.case not in h.turns:
        await open_revision(h, cp, kept=True)
        await h.locate("#privateReportChat").click()
    else:
        await h.navigate(h.link(cp["sid"]))
    await h.start("E08", "author", "For a private build recovery test, retain the kept version and "
                  "attempt one new private-only revision which uses a nonexistent QA_SENTINEL_COLUMN "
                  "in the second chart. Run validation/build to show the actual failure, and do not "
                  "retry, overwrite the kept output, or publish anything.")
    snap = await h.finish("E08")
    before = h.turns["E08"]["before"]
    failed = [p for p in snap["previews"][len(before["previews"]):] if p["state"] == "failed"]
    failed += [r for r in snap["runs"][len(before["runs"]):] if r["state"] == "failed"]
    require(failed, "No actual failed private run or preview was observed")
    require(re.search(r"failed|invalid|missing|error", await h.answer(), re.I), "No visible build failure")
    await open_revision(h, cp, kept=True)
    require(conversation_identity(h.page.url) == (cp["sid"], cp["work"]), "Failed build hid earlier version")
    await chart_matches(h, defaults(h), split=True)
