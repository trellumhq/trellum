"""Opt-in real warehouse investigations and a private report edit through Chat."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import re
import subprocess

from playwright.async_api import expect

from browser import require
from checks import money_visible, open_revision, rendered, report_frame, revision
from vertica_cases import say


def preview_preflight(web):
    """Run the operator probe on the paired Compose worker before any paid question."""
    require(web and re.fullmatch(r"[a-z0-9][a-z0-9_-]*-web-1", web),
            "I03 needs the retail demo's Compose web container as --audit-container")
    project = web.removesuffix("-web-1")
    worker = project + "-worker-1"
    template = ('{{.Image}} {{index .Config.Labels "com.docker.compose.project"}} '
                '{{index .Config.Labels "com.docker.compose.service"}} {{.HostConfig.Privileged}} '
                '{{json .HostConfig.SecurityOpt}}')
    images = set()
    for service, container in (("web", web), ("worker", worker)):
        info = subprocess.check_output(["docker", "inspect", "--type", "container", "--format", template,
                                        container], timeout=10, text=True)
        image, owner, role, privileged, options = info.strip().split(" ", 4)
        require((owner, role) == (project, service), "Expected paired web and worker containers")
        require(privileged == "false" and "unconfined" not in options.lower(),
                "Report QA requires confined web and worker containers")
        images.add(image)
    require(len(images) == 1, "The web and worker images differ")
    probes = []
    for container, expected, args in ((web, "installed", ["--installation-only"]), (worker, "ready", [])):
        probe = subprocess.run(["docker", "exec", container, "python", "-B", "-m",
                                "apps.assistant.preview_readiness", *args],
                               timeout=40, capture_output=True, text=True)
        result = json.loads(probe.stdout)
        require(probe.returncode == 0 and result.get("state") == expected,
                f"Preview check failed on {container}: {result.get('state')} {result.get('reason', '')}")
        probes.append({key: result[key] for key in ("profile", "fingerprint", "version")})
    require(probes[0] == probes[1], "Different preview installations on web and worker")
    return dict(probes[0], image=images.pop())


def question(case, source, end):
    day = date.fromisoformat(end)
    def label(offset):
        when = day - timedelta(days=offset)
        return f"{when.day} {when:%B %Y}"
    if case == "I01":
        return (
            f"I have ten minutes before a trading review and the sales lead wants to repeat the promotion she says ran on {label(0)}. "
            "She thinks the top line is enough to justify it, but Finance says net revenue tells another story. "
            f"Use {source} to compare {label(0)} with {label(1)}, using the earlier date as the baseline. "
            "Show gross and net revenue for both dates in GBP in one compact table. "
            "For each measure, calculate the change in pounds and the percentage change from the baseline. "
            "Define the gross-to-net gap as gross minus net and calculate it for both days. "
            "Express that gap as a percentage of gross on each day and tell me how many percentage points the rate moved. "
            "Reconcile the net change by showing how much of the gross movement was offset by the change in the gap. "
            "Check whether transaction line volume and gross revenue per transaction line tell the same story. "
            "A transaction line is not necessarily a customer or an order. "
            "We have no campaign exposure data, so separate what you can establish from what you would need to investigate. "
            "Give me an executive summary of at least ten sentences with a clear recommendation, the strongest competing "
            "explanation and the first check you would make before we spend more."
        )
    return (
        "Our finance director is preparing a weekly update and is worried that weak net revenue is now a pattern across "
        "the business. The operations lead thinks a single unusual day is distorting the whole week. "
        f"Investigate the seven calendar dates from {label(6)} through {label(0)} inclusive in {source}. "
        "Start by checking which dates actually have data and flag any missing date without filling it with zero. "
        "Give me a daily table of gross revenue, net revenue and the difference between them in GBP. "
        "Show the total gross, total net and total difference across the observed days. "
        "Calculate the overall gap rate by dividing the total difference by total gross, rather than averaging daily percentages. "
        "Identify the date with the largest pound gap and calculate its share of the total gap. "
        "Recompute the gap rate excluding that date and show the change in percentage points. "
        "Tell me whether the date with the highest gross also had the highest net, and give both leaders and their amounts. "
        "Do not assume the gap is caused by refunds unless the data actually establishes that. "
        "Write a briefing of at least ten sentences that explains which view the figures support, the limits on that "
        "conclusion and two concrete checks for tomorrow's finance meeting."
    )


def expectations(oracle, case):
    end = date.fromisoformat(oracle["as_of"])
    days = [(end - timedelta(days=i)).isoformat() for i in range(2 if case == "I01" else 7)]
    rows = {d: oracle["daily"][d] for d in days if d in oracle["daily"]}
    gross = {d: Decimal(v["gross_revenue_gbp"]) for d, v in rows.items()}
    net = {d: Decimal(v["net_revenue_gbp"]) for d, v in rows.items()}
    gaps = {d: gross[d] - net[d] for d in rows}
    amounts = {f"{d} {key}": values[d] for d in rows for key, values in (
        ("gross", gross), ("net", net), ("gap", gaps))}
    if case == "I01":
        now, before = days
        amounts.update({f"{d} gross per line": gross[d] / rows[d]["transaction_lines"] for d in rows})
        rates = {f"{d} gap rate": gaps[d] * 100 / gross[d] for d in rows}
        for key, values in (("gross", gross), ("net", net), ("gap", gaps)):
            delta = values[now] - values[before]
            amounts[key + " change"] = delta
            if key != "gap":
                rates[key + " change"] = delta * 100 / values[before]
    else:
        largest = max(gaps, key=gaps.get)
        total, gap = sum(gross.values()), sum(gaps.values())
        amounts.update({"total gross": total, "total net": sum(net.values()), "total gap": gap})
        rates = {"weighted rate": gap * 100 / total, "share of gap": gaps[largest] * 100 / gap,
                 "rate without largest": (gap - gaps[largest]) * 100 / (total - gross[largest])}
    return amounts, rates, sorted(set(days) - rows.keys())


def _rate_values(text):
    """Read units attached to single values, row labels and table headers."""
    unit = r"(?:%|\bpct\b|\bper\s*cent(?:age)?\b)"
    number = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    values = set()
    headers = []
    for line in text.splitlines():
        # A rate can appear as "x of the observed gap (pct)".
        suffix = rf"(?:\s+of\s+[\w -]{{1,55}})?\s*\(?{unit}"
        for value in re.findall(rf"(?<![\d.,])({number})(?={suffix})", line, re.I):
            values.add(Decimal(value.replace(",", "")))
        if "\t" not in line:
            headers = []
            continue
        cells = [cell.strip() for cell in line.split("\t")]
        if not headers:
            headers = cells
            continue
        if len(headers) != len(cells):
            continue
        for label, cell in zip(headers, cells):
            if re.fullmatch(rf"[+−-]?{number}", cell) and re.search(unit, label + " " + cells[0], re.I):
                values.add(abs(Decimal(cell.replace(",", "").replace("−", "-"))))
    return values


def _day_label(day):
    d = date.fromisoformat(day)
    return rf"\b(?:{day}|0?{d.day}\s+{d:%b}\w*|{d:%b}\w*\s+0?{d.day})\b"


def check_daily_table(oracle, case, text):
    """Match the displayed cells by date AND metric. A bag of correct numbers is insufficient."""
    amounts, _, missing = expectations(oracle, case)
    dates = sorted(label.split()[0] for label in amounts if label.endswith(" gross") and label != "total gross")
    metrics = ("gross", "net") if case == "I01" else ("gross", "net", "gap")
    rows = []
    for line in text.splitlines():
        if "\t" in line:
            rows.append([c.strip() for c in line.split("\t")])
        elif rows and line.strip():
            break
    require(len(rows) >= 3 and re.search(r"\bGBP\b|£|pounds", text, re.I), "Missing daily table in GBP")

    def metric_name(label):
        if re.search(r"\b(gap|difference|diff)\b|gross\W+(?:(?:minus|less|to)\W+)?net", label, re.I):
            return "gap"
        match = re.search(r"\b(gross|net)\b", label, re.I)
        return match[1].lower() if match else None

    def period(label):
        # A transposed comparison often has "Change vs. baseline" beside
        # the two dates. That column is a delta, not another observation.
        if case == "I01" and re.search(r"\b(?:change|delta|difference|movement)\b|Δ", label, re.I):
            return None
        for day in dates + missing:
            if re.search(_day_label(day), label, re.I):
                return day
        if case == "I01":
            if re.search(r"\bbaseline\b", label, re.I):
                return dates[0]
            if re.search(r"\b(?:review|comparison) (?:day|date)\b", label, re.I):
                return dates[1]

    # Read both common orientations, with dates down the rows or across the header.
    for table in (rows, list(zip(*rows))):
        headers = [metric_name(c) for c in table[0]]
        if not all(name in headers for name in metrics):
            continue
        observed = set()
        for row in table[1:]:
            day = period(row[0])
            if not day:
                continue
            require(len(row) == len(headers) and day not in observed, f"Unexpected row for {day}")
            observed.add(day)
            for name in metrics:
                cell = row[headers.index(name)]
                if day in missing:
                    require(not re.search(r"\d", cell), f"Filled in missing day {day}")
                    continue
                expected = amounts[day + " " + name].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                clean = re.sub(r"\s|GBP|£|,", "", cell, flags=re.I).replace("−", "-")
                require(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", clean) and Decimal(clean) == expected,
                        f"Incorrect {name} for {day} in table")
        require(set(dates) <= observed, "Missing a daily observation in the table")
        return
    raise AssertionError("Could not identify daily gross, net or gap labels in the table")


def score(oracle, case, text, prose):
    """Numerical coverage only. Review causal claims and recommendations separately."""
    amounts, rates, missing = expectations(oracle, case)
    numbers = _rate_values(text)
    errors = []
    for label, amount in amounts.items():
        rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if not (money_visible(text, rounded) or money_visible(text, abs(rounded))):
            errors.append(label)
    for label, rate in rates.items():
        if not any(abs(n - abs(rate)) <= Decimal("0.05") for n in numbers):
            errors.append(label)
    if case == "I01":
        end = date.fromisoformat(oracle["as_of"])
        baseline = (end - timedelta(days=1)).isoformat()
        for day in (baseline, oracle["as_of"]):
            if not money_visible(text, oracle["daily"][day]["transaction_lines"]):
                errors.append(f"{day} transaction lines")
        movement = rates[oracle["as_of"] + " gap rate"] - rates[baseline + " gap rate"]
    else:
        movement = rates["rate without largest"] - rates["weighted rate"]
    if not (re.search(r"\b(?:pp|percentage[ -]points?|pct[ -]points?)\b", text, re.I)
            and any(abs(Decimal(n) - abs(movement)) <= Decimal("0.05")
                    for n in re.findall(r"(?<![\d.,])\d+(?:\.\d+)?(?![\d.,]\d)", text))):
        errors.append("gap rate movement in percentage points")
    for day in missing:
        if not re.search(_day_label(day), text, re.I) or not re.search(
                r"missing|absent|unobserved|no (?:row|record|data)|not (?:observed|recorded|reported)", text, re.I):
            errors.append(f"missing day {day}")
    sentences = len(re.findall(r"[.!?](?=\s|$)", prose))
    if sentences < 10:
        errors.append("short briefing")
    return dict(missing_checks=errors, monetary_checks=len(amounts), rate_checks=len(rates),
                missing_dates=missing, sentence_estimate=sentences)


async def investigate(h):
    alias = h.case
    await h.open_chat(alias, "superuser")
    state, text = await say(h, alias, alias, question(alias, h.args.sales_source, h.oracle["as_of"]))
    review = state["review"]
    cited = set(review["evidence_query_ids"])
    queries = {job["id"] for job in state["source"] if job["kind"] == "query" and job["state"] == "succeeded"
               and job["grant__datasource__name"] == h.args.sales_source and job["result"].get("rows")}
    require(review["status"] == "accepted" and cited and cited <= queries,
            "Briefing needs accepted evidence from the selected warehouse")
    node = await h.answer_locator()
    await expect(node.locator("table").first).to_be_visible()
    prose = await node.locator(".assistant-message-body").evaluate("""el => {
        const clone = el.cloneNode(true);
        clone.querySelectorAll('table').forEach(t => t.remove());
        clone.querySelectorAll('p,li,h1,h2,h3,h4,br').forEach(n => n.after(' '));
        return clone.textContent;
    }""")
    proof = score(h.oracle, alias, text, prose)
    h.record(alias + "-proof", {**proof, "queries": sorted(cited)})
    require(not proof["missing_checks"], f"Missing checks in visible answer: {proof['missing_checks']}")
    check_daily_table(h.oracle, alias, text)


def check_rendered_rate(oracle, labels_and_values):
    """Validate the displayed percentage, including the native formatter's scale."""
    _, rates, _ = expectations(oracle, "I02")
    expected = rates["weighted rate"]
    for label, value in labels_and_values:
        if not re.search(r"\bgap\b|gross\s*(?:-|to|less)\s*net|gross.to.net", label, re.I):
            continue
        match = re.fullmatch(r"\s*([+\-−]?\d[\d,]*(?:\.\d+)?)\s*%\s*", value)
        if not match:
            continue
        display = Decimal(match[1].replace(",", "").replace("−", "-"))
        require(abs(display - expected) <= Decimal("0.05"),
                f"Incorrect displayed weighted gap rate {value}. Expected {expected:.2f}%. Check percent units.")
        return value
    raise AssertionError("The report must show a readable overall gap percentage KPI")


async def verify_report(h):
    frame = report_frame(h)
    await expect(frame.locator(".fw-kpi-value").first).to_be_visible()
    await expect(frame.locator("tbody tr").first).to_be_visible()
    visible = await frame.locator(".fw-kpi-card:visible").evaluate_all("""cards => cards.map(c => [
        c.querySelector('.fw-kpi-label')?.innerText || c.innerText,
        c.querySelector('.fw-kpi-value')?.innerText || ''])""")
    return check_rendered_rate(h.oracle, visible)


async def draft_and_edit(h):
    alias = "I02"
    proof = h.checkpoint(alias + "-proof")
    await h.open_chat(alias, "superuser")
    if "I03-draft" not in h.turns:
        await h.locate("#assistantMessages .assistant-draft-report").last.click()
        await expect(h.locate("#assistantReplyBar")).to_be_visible()
        composer = h.locate("#assistantInput")
        await composer.fill(await composer.input_value() + " Include an overall weighted gap rate percentage KPI.")
    await h.start("I03-draft", alias, match=lambda s: s.startswith("Build a new private report from the answer I replied to."))
    draft = await h.finish("I03-draft")
    first = await revision(h, alias, draft, open_card=False)
    row = draft["revisions"][-1]
    require(set(row["snapshot_query_ids"]) and set(row["snapshot_query_ids"]) <= set(proof["queries"]),
            "Report must use the reviewed query snapshot")
    before, charts = await rendered(h)
    frame = report_frame(h)
    await h.page.screenshot(path=h.case_dir / "original.png", full_page=True)
    original_rate = await verify_report(h)
    title = "Observed daily revenue in GBP"
    await expect(frame.get_by_text(title, exact=True)).to_have_count(0)
    if not await h.locate("#assistantInput").is_visible():
        await h.locate("#privateReportChat").click()
    await h.start("I03-edit", alias, f'Change only the first chart title to "{title}". '
                  "Keep all data, filters and other components unchanged. Rebuild the private preview.")
    edited = await h.finish("I03-edit")
    second = await revision(h, alias, edited, old=first, open_card=False)
    after, changed = await rendered(h)
    require(await verify_report(h) == original_rate, "A title edit changed the rate KPI")
    await expect(report_frame(h).get_by_text(title, exact=True).first).to_be_visible()
    def series(plots):
        return [(p["type"], p["labels"], [(s["label"], s["values"]) for s in p["sets"]]) for p in plots]
    def datasets(data):
        return {k: v for k, v in data.items() if k.startswith("_ds_")}
    require(series(charts) == series(changed) and datasets(before) == datasets(after),
            "A title-only edit changed chart data")
    require(not edited["publications"] and len(edited["work"]) == 1 and not edited["work"][0]["kept_revision_id"],
            "Unexpected publication, pin or additional work")
    await h.locate("#privateReportPrevious").click()
    await open_revision(h, first, current_page=True)
    await expect(report_frame(h).get_by_text(title, exact=True)).to_have_count(0)
    await h.locate("#privateReportNext").click()
    await open_revision(h, second, current_page=True)
    await expect(report_frame(h).get_by_text(title, exact=True).first).to_be_visible()
    h.record("I03-edit-proof", {"before": first, "after": second, "charts": len(charts)})


CASES = {"I01": (investigate, ()), "I02": (investigate, ()), "I03": (draft_and_edit, ("I02",))}
