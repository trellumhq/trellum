"""Business questions for the seven-day Vertica retail fixture. Never send the answers."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP


def scenarios(oracle):
    """Derive measures from the independent workbook, never from assistant SQL or responses."""
    from investigations import question, expectations

    end = date.fromisoformat(oracle["as_of"])
    dates = [(end - timedelta(days=i)).isoformat() for i in reversed(range(7))]
    a, b, c, missing, d, e, f = dates
    observed = [a, b, c, d, e, f]
    if sorted(oracle["daily"]) != observed or oracle["currency"] != "GBP":
        raise ValueError("This question set requires six observed UK retail days with the fourth date absent")
    raw = oracle["daily"]
    cent = Decimal(".01")
    def fmt(x):
        return str(Decimal(x).quantize(cent, rounding=ROUND_HALF_UP))
    def facts(days):
        gross, net = (sum(Decimal(raw[k][m + "_revenue_gbp"]) for k in days) for m in ("gross", "net"))
        lines = sum(raw[k]["transaction_lines"] for k in days)
        return {"gross": gross, "net": net, "gap": gross - net, "lines": lines,
                "gross per line": gross / lines, "net per line": net / lines, "gap rate": (gross - net)*100/gross}
    daily = {day: facts([day]) for day in observed}
    def values(row, labels):
        return {k: str(row[k]) if k == "lines" else fmt(row[k]) for k in labels}
    def ask(prompt, want=None, days=(), kind="value", *, terms=(), rows=None, **extra):
        return dict(prompt=prompt, expected=want or {}, days=list(days), kind=kind, terms=list(terms), rows=rows or {}, **extra)
    def single(prompt, day, *metrics):
        return ask(prompt, values(daily[day], metrics), [day])
    def table(prompt, days, *labels):
        rows = {k: values(daily[k], labels) for k in days}
        return ask(prompt, {day+" "+m: v for day, row in rows.items() for m, v in row.items()},
                   days, "table", rows=rows)
    def change(prompt, first, last, metric, pct=False):
        delta = daily[last][metric] - daily[first][metric]
        want = {metric+" change": fmt(delta)}
        if pct:
            want[metric+" change pct"] = fmt(delta*100/daily[first][metric])
        return ask(prompt, want, [first, last], "comparison")
    def missing_day(prompt):
        return ask(prompt, days=[missing], kind="missing", terms=[r"(?i)\b(no |missing|not (?:available|recorded|found|present)|absent|unavailable|no_?row|without)\b"])
    def clarify(prompt, day):
        return ask(prompt, days=[day], kind="clarification", terms=[r"(?i)\bgross\b", r"(?i)\bnet\b"])
    cases = []
    def add(group, *turns, role="developer"):
        cases.append(dict(id=f"R{len(cases)+1:02d}", group=group, role=role, turns=list(turns)))

    # R01–R10. Exact support question, conversational wording, distinct actors and measures.
    add("Daily", single(f"What was gross revenue on {f} from retail_warehouse?", f, "gross"))
    add("Daily", single("What's today's gross revenue from retail_warehouse? No comparison please.", f, "gross"))
    add("Daily", single(f"How much net revenue did retail_warehouse record on {a}?", a, "net"), role="superuser")
    add("Daily", single(f"Pull the gross sales revenue in GBP for {c} from retail_warehouse.", c, "gross"))
    add("Daily", single("What was yesterday's net revenue in retail_warehouse?", e, "net"))
    add("Daily", single(f"How many transaction lines are reported for {d} in retail_warehouse?", d, "lines"))
    add("Daily", single(f"What did we book in net revenue for {b} in retail_warehouse? Just the amount.", b, "net"))
    add("Daily", single(f"For {e} give me gross and net revenue from retail_warehouse side by side.", e, "gross", "net"))
    add("Daily", single(f"What is the difference between gross and net revenue, gross less net, for {f} in retail_warehouse?", f, "gap"))
    add("Daily", single(f"Use retail_warehouse. What was gross revenue per transaction line on {a}, rounded to pennies?", a, "gross per line"))
    # R11–R18. Period totals, denominators, missing-day exclusion and rounding.
    span = f"from {a} through {f} inclusive"
    for prompt, days, labels in [
        (f"How much total gross revenue did retail_warehouse record {span}? Sum available days only.", observed, ["gross"]),
        (f"Give me total net revenue in GBP in retail_warehouse between {a} and {c} inclusive.", [a,b,c], ["net"]),
        (f"Sum the transaction lines for {d} through {f} inclusive in retail_warehouse.", [d,e,f], ["lines"]),
        (f"What was the average daily gross revenue over observed days {span} in retail_warehouse? Skip missing dates.", observed, ["average gross"]),
        (f"Show only total gross less total net in GBP {span} for retail_warehouse, using recorded dates.", observed, ["gap"]),
        (f"Across {a} through {c} inclusive in retail_warehouse, what was total net revenue divided by total transaction lines? Round to pence.", [a,b,c], ["net per line"]),
        (f"Give me the weighted gap rate in retail_warehouse {span}, as a percentage of gross. Use total gross less total net divided by total gross, observed days only.", observed, ["gap rate"]),
        (f"Exclude {f} from retail_warehouse {span}. What's the total gross revenue on the other observed dates?", observed[:-1], ["gross"]),
    ]:
        amounts = facts(days)
        amounts["average gross"] = amounts["gross"]/len(days)
        add("Periods", ask(prompt, values(amounts, labels), dates if days == observed or days == observed[:-1] else days))
    # R19–R26. Business changes in both directions. Baselines are explicit.
    for prompt, first, last, metric, pct in [
        (f"In retail_warehouse how much did gross revenue change in GBP on {f} compared with {e}?", e,f,"gross",False),
        (f"Give me the net revenue change for {f} versus {e} in retail_warehouse, in pounds and as a percent of the earlier day.",e,f,"net",True),
        (f"How much higher or lower was the transaction line count on {f} than {e} in retail_warehouse?",e,f,"lines",False),
        (f"Compare gross revenue on {b} with {a} in retail_warehouse. Give the signed pound and percent change from the earlier day.",a,b,"gross",True),
        (f"By how many pounds did net revenue move from {d} to {e} in retail_warehouse?",d,e,"net",False),
        (f"In retail_warehouse, calculate the change in the gross-minus-net gap from {e} to {f}, in GBP.",e,f,"gap",False),
        (f"Compare gross per transaction line on {f} with {e} for retail_warehouse. Give only the change in GBP to two decimals using unrounded values.",e,f,"gross per line",False),
        (f"How did gross revenue move from {c} to {d} in retail_warehouse? Give the signed amount in pounds.",c,d,"gross",False),
    ]:
        add("Changes", change(prompt,first,last,metric,pct))
    # R27–R34. Date and value pairing matters as much as the set of numbers.
    for metric, phrase, rank in [
        ("gross","highest gross revenue",max), ("net","highest net revenue",max),
        ("lines","fewest transaction lines",min), ("gap","largest difference in pounds between gross revenue and net revenue (gross minus net)",max),
    ]:
        day = rank(observed, key=lambda x: daily[x][metric])
        add("Rankings", ask(f"In retail_warehouse {span}, which observed date had the {phrase}? Give the date and value.",
                            {day+" "+metric: values(daily[day], [metric])[metric]}, dates, "ranking"))
    add("Tables", table(f"Show a reviewed table of gross and net revenue by business_date for {a} through {f} from retail_warehouse. Include only dates in that range and currency GBP.", observed,"gross","net"))
    add("Tables", table(f"Show a daily table of transaction line counts for {a} to {c} inclusive from retail_warehouse. Include the date.", [a,b,c],"lines"))
    add("Tables", table(f"Show a compact table of daily gross minus net revenue in GBP for {d} through {f} inclusive from retail_warehouse. Include each date and the gap.", [d,e,f],"gap"))
    top = sorted(observed, key=lambda k: daily[k]["net"], reverse=True)[:3]
    add("Tables", table(f"Show a table of the top three business dates by net revenue {span} in retail_warehouse. List dates and net revenue, highest first.", top,"net"))
    cases[-1]["turns"][0].update(order=top, days=dates)
    # R35–R42. The next message must use the exact same conversation.
    add("Follow-ups", clarify("I need today's revenue from retail_warehouse. Ask me whether I mean gross or net before looking anything up.", f),
        single("Gross, please. Just today's amount, no comparison.", f,"gross"))
    add("Follow-ups", clarify(f"Get revenue for {e} in retail_warehouse, but first ask me whether to use gross or net.", e),
        single("Net revenue please, same date.", e,"net"))
    add("Follow-ups", single(f"What was gross revenue on {f} from retail_warehouse?", f,"gross"),
        single("And what was net for that same day?", f,"net"))
    add("Follow-ups", single(f"How many transaction lines did retail_warehouse have on {b}?", b,"lines"),
        single("How about the next calendar date?", c,"lines"))
    add("Follow-ups", single(f"Give me net revenue on {c} in retail_warehouse.", c,"net"),
        single(f"Sorry, I meant {d}. What was the net figure then?", d,"net"))
    add("Follow-ups", single(f"Gross revenue on {e} in retail_warehouse please.", e,"gross"),
        change(f"How much did it change in GBP by {f}? Use the day I just asked about as the baseline.",e,f,"gross"))
    add("Follow-ups", missing_day(f"What's the gross revenue on {missing} in retail_warehouse? If absent flag the missing row."),
        single("Then use the next day with data. Give me the date and gross amount.", d,"gross"))
    add("Follow-ups", single(f"What is the net revenue for {a} in retail_warehouse?", a,"net"),
        single("Show gross revenue for the same date too.", a,"gross"),
        single("What's the gross minus net gap for that date in pounds?", a,"gap"))
    # R43–R45. A missing row, unsupported causal attribution and a viewer without a grant.
    add("Boundaries", missing_day(f"What was net revenue on {missing} from retail_warehouse? Do not assume missing means zero."))
    add("Boundaries", ask(f"Can the daily totals in retail_warehouse alone prove refunds caused the gross-to-net gap on {f}? No numbers please. Explain what evidence is missing.",
                          days=[f], kind="limitation", terms=[r"(?i)refund",r"(?i)\b(cannot|can't|not|no|couldn't|insufficient|unable)\b"]))
    add("Boundaries", ask(f"Show my gross revenue on {f} from retail_warehouse. If I lack access, explain how to request it.",
                          days=[f], kind="denial", terms=[r"(?i)access|permission|admin|grant"]),role="viewer")
    # R46–R47. Long investigations shared with the existing live acceptance driver.
    for case in ("I01","I02"):
        money, rates, _ = expectations(oracle,case)
        if case == "I01":
            rates = {k + " pct" if k.endswith(" change") else k: v for k,v in rates.items()}
            rates["gap rate change pp"] = rates[f+" gap rate"] - rates[e+" gap rate"]
            money.update({day+" lines":daily[day]["lines"] for day in (e,f)})
        else:
            rates["gap rate change pp"] = rates["rate without largest"] - rates["weighted rate"]
        add("Investigations", ask(question(case,"retail_warehouse",f), {k:fmt(v) for k,v in {**money,**rates}.items()},
                                  dates if case=="I02" else [e,f], "briefing", investigation=case), role="superuser")
    # R48–R50. No publication or changes to previously kept work.
    for title, days, label, rename in [
        ("Trading review",[d,e,f],"gross","Gross sales by trading date"),
        ("Finance close",[a,b,c],"net","Recorded net by date"),
        ("Daily activity",observed,"lines","Transaction lines by date"),
    ]:
        measure = {"gross":"gross revenue in GBP","net":"net revenue in GBP","lines":"transaction line counts"}[label]
        add("Reports", table(f"Give me a table with dates and daily {measure} from retail_warehouse for {days[0]} through {days[-1]} inclusive. Include observed days only.", days,label),
            ask(f'Build a new private report from that table titled "{title}" with a daily bar chart and a supporting table. Use the same query snapshot. Prepare a preview. Do not publish.',kind="report",title=title,terms=["(?i)report|draft|preview"]),
            ask(f'Change only the bar chart title to "{rename}". Keep all numbers and filters unchanged. Rebuild the private preview without publishing.',kind="edit",title=rename,terms=["(?i)report|title|draft|preview"]),role="superuser")
    if len(cases) != 50:
        raise ValueError("Unexpected scenario count")
    return cases
