"""Offline checks of visible retail Chat answers against independently computed facts.

Only unambiguous claims can pass automatically. Keep unsupported phrasings and
extra numbers for a human to inspect, even when all required facts were found.
"""
from __future__ import annotations

import re
from decimal import Decimal


_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_MONTH = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
_PROSE_DATE = re.compile(
    rf"\b(?:(\d{{1,2}})(?:st|nd|rd|th)? +({_MONTH})|({_MONTH})\.? +(\d{{1,2}})(?:st|nd|rd|th)?)"
    r"(?:,? +(\d{4}))?\b", re.I,
)
_NUMBER = re.compile(
    r"(?:(?P<sign>[+-]) *)?(?:£ *|\bGBP *)?(?:(?P<inner>[+-]) *)?"
    r"(?P<digits>(?:\d{1,3}(?:[, ]\d{3})+|\d+)(?:\.\d+)?|\.\d+)", re.I,
)
_GAP = r"(?:total +)?gross(?: +revenue)?(?:[ -]+(?:minus|to|less)[ -]+| *- *)(?:total +)?net(?: +revenue)?"
_DOWN = r"\b(?:down|lower|less|fewer|fell|fallen|fall|decreas(?:e|ed)|declin(?:e|ed)|drop(?:ped)?|lost|loss|narrowed|minus|negative)\b"
_UP = r"\b(?:up|higher|more|rose|risen|rise|increas(?:e|ed)|grew|growth|gain(?:ed)?|widened|plus|positive)\b"
_CHANGE = r"\b(?:change[ds]?|delta|movement|moved|difference vs|vs\.? baseline)\b|Δ"
_PP = r"\b(?:pp|(?:percentage|pct)[ -]points?)\b"
_PCT = r"%|\b(?:pct|per *cent(?:age)?)\b"


def _dates(text, days, extra):
    def canonical(match):
        first, month, other_month, last, year = match.groups()
        suffix = f"-{_MONTHS.index((month or other_month)[:3].lower()) + 1:02d}-{int(first or last):02d}"
        if year:
            return year + suffix
        possible = [day for day in days if day.endswith(suffix)]
        if len(possible) == 1:
            return possible[0]
        extra.append(match[0])
        return " "

    return _PROSE_DATE.sub(canonical, text)


def _numbers(text):
    # Keep offsets into the original claim but don't parse the dates as amounts.
    return list(_NUMBER.finditer(_ISO.sub("~" * 10, text)))


def _prose(sentence):
    """Split neighbouring claims at prose boundaries, preserving a shared date."""
    numbers = _numbers(sentence)
    days = set(_ISO.findall(sentence))
    start = 0
    previous = ""
    for i, number in enumerate(numbers):
        end = len(sentence)
        if i + 1 < len(numbers):
            between = sentence[number.end():numbers[i + 1].start()]
            boundary = re.search(r"[,;]|\b(?:and|but|while|versus|whereas|with)\b", between, re.I)
            end = number.end() + (boundary.end() if boundary else len(between))
        context = sentence[start:number.start()] + "#" + sentence[number.end():end]
        if len(days) == 1 and not _ISO.search(context):
            context += " " + next(iter(days))
        # A parenthetical percent often follows a signed pound change.
        if previous.endswith("(") and _unit(context) == "pct" and not _metric(context):
            context = previous[:-1] + context
        yield number, context, False
        previous = context.rstrip()
        start = end


def _claims(text):
    headers = None
    for line in text.splitlines():
        if "\t" not in line and "|" not in line:
            headers = None
            line = re.sub(r"^\s*\d{1,2}[.)] +(?=\S)", "", line)
            for sentence in re.split(r"(?<=[.!?;]) +", line):
                yield from _prose(sentence)
            continue

        cells = [c.strip() for c in line.strip("|").split("\t" if "\t" in line else "|")]
        if not headers and not _numbers(line):
            headers = cells
            continue
        for column, cell in enumerate(cells):
            header = headers[column] if headers and len(headers) == len(cells) else ""
            for number in _numbers(cell):
                # Reading both the stub and the column header also handles
                # transposed tables with dates along the top.
                context = cell[:number.start()] + "#" + cell[number.end():]
                if column:
                    context = cells[0] + " " + context
                yield number, header + " " + context, True


def _metric(context):
    """Return one metric only when the text identifies it without its amount."""
    text = context.lower().replace("_", " ")
    text = re.sub(_GAP, "gap", text)
    if re.search(r"\b(?:weighted rate|rate without largest)\b", text):
        return "gap rate"
    if re.search(r"\bgap rate\b|\bgap as a (?:share|percentage) of gross\b|\bgap (?:%|pct)", text):
        return "gap rate"
    if re.search(r"\bshare\b", text):
        return "share"
    text = re.sub(r"\b(?:difference|diff)\b", "gap", text)
    text = re.sub(r"\b(?:transaction[ -])?lines?\b", "lines", text)
    metrics = set(re.findall(r"\b(?:gross|net|gap|lines)\b", text))
    if "lines" in metrics and re.search(r"\bper[ -]lines\b|/ *lines\b", text):
        metrics.remove("lines")
        if len(metrics) == 1:
            return metrics.pop() + " per line"
        return None
    if len(metrics) == 1:
        return metrics.pop()


def _unit(text):
    if re.search(_PP, text, re.I):
        return "pp"
    if re.search(_PCT, text, re.I):
        return "pct"
    if re.search(r"£|\b(?:GBP|pounds?|sterling)\b", text, re.I):
        return "GBP"


def _expected_unit(label):
    if label.endswith(" pp"):
        return "pp"
    if label.endswith((" pct", " rate", "share")) or label in {"share of gap", "rate without largest"}:
        return "pct"
    if _metric(label) == "lines":
        return "count"
    return "GBP"


def _identify(context, labels, unit, sign):
    metric = _metric(context)
    dates = set(_ISO.findall(context))
    movement = bool(sign or re.search(f"{_CHANGE}|{_UP}|{_DOWN}", context, re.I))
    candidates = [label for label in labels if metric and _metric(label) == metric]
    if movement and any("change" in label for label in candidates):
        candidates = [label for label in candidates if "change" in label]
    else:
        candidates = [label for label in candidates if "change" not in label]
    if dates and any(_ISO.match(label) for label in candidates):
        candidates = [label for label in candidates if dates == {label[:10]}]
    else:
        candidates = [label for label in candidates if not _ISO.match(label)]
    if "weighted rate" in candidates and "rate without largest" in candidates:
        excluded = re.search(r"\b(?:exclud\w*|without|remov\w*)\b", context, re.I)
        return "rate without largest" if excluded else "weighted rate"
    if len(candidates) > 1:
        candidates = [label for label in candidates if _expected_unit(label) == unit
                      or (not unit and _expected_unit(label) in {"GBP", "count"})]
    if len(candidates) == 1:
        label = candidates[0]
        if label.startswith("average ") and not re.search(r"\b(?:average|mean|avg)\b", context, re.I):
            return None
        return label


def score_turn(spec, text):
    """Return a JSON-safe verdict, diagnostic issues and unaccounted visible numbers."""
    rows = spec.get("rows", {})
    cells = {f"{day} {metric}": amount for day, row in rows.items() for metric, amount in row.items()}
    expected = {**spec.get("expected", {}), **cells}
    days = set(spec.get("days", [])) | set(rows)
    days.update(label[:10] for label in expected if _ISO.match(label))
    missing = [f"Missing term /{term}/" for term in spec.get("terms", []) if not re.search(term, text, re.I)]
    if not text.strip() or (not expected and not spec.get("terms")):
        missing.append("No answer or no required facts to verify")
    extra = []
    text = _dates(text.replace("−", "-").replace("\u00a0", " ").replace("\u202f", " "), days, extra)
    extra.extend(day for day in _ISO.findall(text) if day not in days)
    wrong, review, verified, order = [], [], set(), []
    if extra:
        review.append("Unexpected or ambiguous date")
    if spec["kind"] == "missing" and re.search(r"\bzero\b", text, re.I):
        review.append("Check whether missing data was presented as zero")
    claims = list(_claims(text))
    for number, context, table in claims:
        raw = number[0].strip()
        amount = Decimal(number["digits"].replace(",", "").replace(" ", ""))
        context = re.sub(_GAP, "gap", context, flags=re.I)
        unit = _unit(raw + " " + context)
        sign = number["sign"] or number["inner"]
        label = _identify(context, expected, unit, sign)
        # A request for just the amount can have an answer like "£901.00".
        if (spec["kind"] == "value" and len(expected) == len(claims) == 1
                and re.fullmatch(re.escape(raw) + r" *(?:GBP|pounds?|%|pct)?[. ]*", text.strip(), re.I)
                and not _ISO.match(next(iter(expected)))):
            label = next(iter(expected))
        down = bool(re.search(_DOWN, context, re.I))
        up = bool(re.search(_UP, context, re.I))
        negated = re.search(r"\b(?:not|never|no)\b|n['’]t\b", context, re.I)
        if amount == 0 and not negated and (spec["kind"] == "missing" or (
            table and rows and set(_ISO.findall(context)) - set(rows)
        )):
            wrong.append(f"Zero supplied for a missing observation ({raw})")
        elif not label:
            review.append(f"Unresolved date or metric for {raw}")
        elif (negated or (up and down) or (number["sign"] and number["inner"])
              or ("change" in label and re.search(r"\b(?:to|from) *#", context, re.I))
              or re.search(r"\( *# *\)|# *(?:[kmb]\b|thousand|million|billion)", context, re.I)):
            review.append(f"Ambiguous claim for {label} ({raw})")
        elif re.search(r"[$€¥]|\b(?:USD|EUR|dollars?|euros?)\b", context, re.I):
            wrong.append(f"Incorrect currency for {label} ({raw})")
        elif unit and unit != _expected_unit(label):
            wrong.append(f"Incorrect unit for {label} ({raw})")
        elif not unit and _expected_unit(label) in {"pct", "pp"}:
            review.append(f"Unclear unit for {label} ({raw})")
        else:
            target = Decimal(expected[label])
            if amount != abs(target):
                wrong.append(f"{label} expected {target}, found {raw}")
            elif (up and sign == "-") or (down and sign == "+"):
                wrong.append(f"Contradictory direction for {label} ({raw})")
            elif target < 0 and not (sign or down or up):
                review.append(f"Unclear direction for {label} ({raw})")
            elif (down or sign == "-") != (target < 0) and amount:
                wrong.append(f"Incorrect direction for {label} ({raw})")
            else:
                if label in cells and table and label[:10] not in order:
                    order.append(label[:10])
                if label not in cells or table:
                    verified.add(label)
                continue
        extra.append(raw)
    missing.extend(f"Missing {label}" for label in expected if label not in verified)
    if spec.get("order") and order != list(spec["order"]):
        missing.append("Dates not presented in the required order")
    verdict = "wrong_number" if wrong else "review" if review else "incomplete" if missing else "pass"
    return {"verdict": verdict, "issues": wrong + review + missing, "numbers": extra}
