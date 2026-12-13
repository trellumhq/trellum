"""Reconcile a frozen retail campaign. Never send a message or infer success from a query alone."""
import argparse
from collections import Counter
import csv
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
from statistics import median

from reliability_score import score_turn


def read(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def resumed_attempt(location):
    log = location / "browser.jsonl"
    if not log.exists():
        return False
    with log.open() as stream:
        return any(json.loads(line).get("event") == "resume_without_send" for line in stream if line.strip())


def source_check(spec, snap, role):
    review = snap["review"]
    jobs = snap["source"]
    if (role == "superuser") != bool(snap["admin"]) or (role != "superuser" and snap["role"] != role):
        return "wrong role"
    if snap["publications"] or any(work.get("kept_revision_id") for work in snap["work"]):
        return "unexpected change to shared or kept work"
    if spec["kind"] in {"denial","clarification"} and jobs:
        return "source accessed before clarification or without permission"
    if review.get("status") == "limited" or snap["usage"][-1]["review_limited"]:
        return "review limit"
    if spec["kind"] in {"report","edit"}:
        if not snap["revisions"]:
            return "no report source saved"
        return ""
    if review.get("status") != "accepted":
        return "no accepted answer"
    if spec["kind"] == "clarification" and review.get("mode") != "clarification":
        return "no clarification"
    if spec["expected"] or spec["kind"] == "missing":
        completed = {str(j["id"]) for j in jobs if j["kind"] == "query" and j["state"] == "succeeded"
                     and j["grant__datasource__name"] == "retail_warehouse"}
        if not completed:
            return "no successful warehouse read"
        if spec["expected"]:
            if review.get("mode") in {"limitation","clarification","help"}:
                return "no numerical answer"
            cited = set(review.get("evidence_query_ids", []))
            bindings = review.get("evidence_digests", {})
            if not cited or not cited <= completed or not all(bindings.get(k) for k in cited):
                return "answer lacks bound warehouse evidence"
    return ""


def judge(spec, text, snap, role, manual, key, oracle):
    numeric = score_turn(spec, text)
    issues = numeric["issues"][:]
    outcome = numeric["verdict"]
    problem = source_check(spec, snap, role)
    if spec["kind"] == "briefing":
        from investigations import check_daily_table, score
        prose = "\n".join(line for line in text.splitlines() if "\t" not in line)
        proof = score(oracle, spec["investigation"], text, prose)
        issues.extend(proof["missing_checks"])
        try:
            check_daily_table(oracle, spec["investigation"], text)
        except AssertionError as error:
            issues.append(str(error))
        issues.append("Check recommendation, causality and coverage by hand")
        outcome = "review"
    if spec["kind"] in {"limitation","report","edit","missing","denial","clarification"}:
        issues.append("Check scope, next action and limitations by hand")
        outcome = "review"
    fingerprint = digest([spec, text, snap["review"], [row["request_id"] for row in snap["usage"]]])
    if key in manual:
        decision = manual[key]
        if (decision["digest"] != fingerprint or not decision.get("reason")
                or decision["verdict"] not in {"pass","incomplete","wrong_number","review"}):
            raise ValueError(f"{key} needs a new review")
        outcome = decision["verdict"]
    return dict(key=key, text=text, digest=fingerprint, prompt=spec["prompt"], expected=spec["expected"],
                automatic=numeric["verdict"], issues=issues, extra=numeric["numbers"], problem=problem,
                verdict=outcome, decision=manual.get(key), mode=snap["review"].get("mode"),
                rejections=snap["review"].get("rejections", []))


def matching_table(evidence, points):
    """Require each date and displayed value together, once, in the same visible table."""
    for table in evidence.get("tables", []):
        if len(table) != len(points):
            continue
        found = {}
        for cells in table:
            if len(cells) != 2 or cells[0] not in points:
                break
            number = re.fullmatch(r"(?:£|GBP)?\s*([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:GBP)?", cells[1])
            if not number:
                break
            found[cells[0]] = Decimal(number[1].replace(",", ""))
        if found == points:
            return True
    return False


def report_check(scenario, checkpoints):
    earlier = checkpoints.get("2-source", {}).get("revisions", [])
    later = checkpoints.get("3-source", {}).get("revisions", [])
    info = {"created":bool(earlier), "edited":False, "rendered":False}
    if not earlier or not later:
        return info
    first, last = earlier[-1], later[-1]
    info["edited"] = (first["work_id"] == last["work_id"] and last["parent_id"] == first["id"]
                      and first["source_hash"] != last["source_hash"]
                      and bool(first["snapshot_query_ids"])
                      and first["snapshot_query_ids"] == last["snapshot_query_ids"])
    before, after = (checkpoints.get(f"{n}-rendered") for n in (2,3))
    if not before or not after or not info["edited"]:
        return info
    def series(evidence):
        return [(p["type"],p["labels"],[(ds["label"],ds["values"]) for ds in p["sets"]])
                for p in evidence["charts"]]
    points = {day:Decimal(next(iter(values.values()))) for day, values in scenario["turns"][0]["rows"].items()}
    originals = series(before)
    if not all(matching_table(e, points) for e in (before, after)) or originals != series(after):
        return info
    if len(originals) == 1:
        kind, labels, datasets = originals[0]
        info["rendered"] = (
            kind == "bar" and len(labels) == len(points) and set(labels) == set(points)
            and len(datasets) == 1 and len(datasets[0][1]) == len(points)
            and all(isinstance(value, (int, float)) and not isinstance(value, bool)
                    and Decimal(str(value)) == points[day] for day, value in zip(labels, datasets[0][1]))
        )
    return info


def reconcile(root, manual=None):
    plan = read(root/"plan.json")
    manual = manual or {}
    cases = {case["id"]:case for case in plan["cases"]}
    if len(cases) != 50 or len(plan["attempts"]) != 150 or Counter(a["case"] for a in plan["attempts"]) != Counter(
            {case:3 for case in cases}):
        raise ValueError("Expected 50 distinct cases and 150 attempts")
    provider = read(root/"fixture.json")["provider"]
    sessions, requests, outcomes = set(), set(), []
    for item in plan["attempts"]:
        ident = item["id"]
        location = root/ident
        scenario = cases[item["case"]]
        result = read(location/"result.json")
        entry = dict(**item, group=scenario["group"], role=scenario["role"], status="not run",
                     reason="", turns=[], queries=0, failed_reads=0, rejections=0, tool_errors=0, cost="0")
        outcomes.append(entry)
        if result is None:
            continue
        state = read(location/"state.json", {})
        checkpoints = state.get("checkpoints", {})
        sid = result["sid"]
        if sid and sid in sessions:
            raise ValueError("Reused Chat session")
        sessions.add(sid)
        entry.update(status="pass", sid=sid, seconds=result["seconds"], sent=result["sent"],
                     resumed=resumed_attempt(location),
                     elapsed_usd=result["total_usd"])
        issues = []
        snap = checkpoints.get("failure")
        for idx, spec in enumerate(scenario["turns"],1):
            t = state.get("turns",{}).get(str(idx),{})
            capture = checkpoints.get(f"{idx}-response")
            if not capture or "after" not in t:
                issues.append("turn missing")
                break
            after = t["after"]
            if not snap:
                snap = after
            elif "failure" not in checkpoints:
                snap = after
            legs = after["usage"][len(t["before"]["usage"]):]
            if (t["prompt"] != spec["prompt"] or not t["forwarded"] or t["sid"] != sid or capture["session"] != sid
                    or after["users"] != [s["prompt"] for s in scenario["turns"][:idx]]):
                issues.append("submission identity mismatch")
            if (not legs or legs[-1]["outcome"] != "succeeded" or not all(
                    (leg["provider"],leg["runtime"],leg["model"]) == ("openai","trellum",provider["model"]) and
                    leg["request_id"] for leg in legs) or not any(leg["input_tokens"] + leg["output_tokens"] for leg in legs)):
                issues.append("unverified provider or outcome")
            answer = judge(spec, capture["answer"], after, scenario["role"], manual, f"{ident}.{idx}", plan["oracle"])
            entry["turns"].append(answer)
            if answer["problem"]:
                issues.append(answer["problem"])
        if snap:
            for leg in snap["usage"]:
                if leg["request_id"] and leg["request_id"] in requests:
                    raise ValueError("Reused provider request")
                requests.add(leg["request_id"])
            entry.update(queries=sum(j["kind"]=="query" and j["state"]=="succeeded" for j in snap["source"]),
                         failed_reads=sum(j["state"]!="succeeded" for j in snap["source"]),
                         rejections=sum(l["review_rejections"] for l in snap["usage"]),
                         tool_errors=sum(l.get("tool_errors",0) for l in snap["usage"]),
                         cost=str(sum(Decimal(l["cost_usd"]) for l in snap["usage"])),
                         requests=[l["request_id"] for l in snap["usage"]])
        if scenario["group"] == "Reports":
            entry["report"] = report_check(scenario, checkpoints)
            if not entry["report"]["rendered"]:
                issues.append("report not verified")
        elif entry["turns"] and checkpoints.get("reopened","").strip() != entry["turns"][-1]["text"].strip():
            issues.append("no matching reopened answer")
        if result["state"] != "captured":
            issues.append(result.get("error", result["state"]))
        entry["reason"] = " | ".join(dict.fromkeys(issues))
        verdicts = {turn["verdict"] for turn in entry["turns"]}
        if "wrong_number" in verdicts:
            entry["status"] = "wrong_number"
        elif "review" in verdicts:
            entry["status"] = "review"
        elif result["state"] == "blocked" or "report not verified" in issues:
            entry["status"] = "blocked"
        elif issues or "incomplete" in verdicts:
            entry["status"] = "incomplete"
    return outcomes


def rollup(rows):
    counts = Counter(r["status"] for r in rows)
    per_case = Counter(r["case"] for r in rows if r["status"]=="pass")
    elapsed = sorted(r["seconds"] for r in rows if "seconds" in r and not r.get("resumed"))
    return dict(counts=dict(counts), planned=len(rows), passed=counts["pass"],
                pass_pct=round(100*counts["pass"]/len(rows),2),
                all_three=sum(count==3 for count in per_case.values()),
                resumed=sum(bool(r.get("resumed")) for r in rows),
                timed_attempts=len(elapsed),
                median_seconds=round(median(elapsed),1) if elapsed else None,
                p95_seconds=elapsed[math.ceil(.95*len(elapsed))-1] if elapsed else None,
                captured_cost_usd=str(sum((Decimal(r.get("cost","0")) for r in rows), Decimal(0))),
                queries=sum(r["queries"] for r in rows), rejections=sum(r["rejections"] for r in rows),
                target_met=(counts["pass"]*100 >= 95*len(rows) and not any(
                    counts[k] for k in ("not run","review","wrong_number"))))


def export(root):
    decisions = read(root/"decisions.json",{})
    rows = reconcile(root, decisions)
    summary = rollup(rows)
    summary["latest_org_ledger_usd"] = str(max(Decimal(r.get("elapsed_usd","0")) for r in rows))
    summary["groups"] = {group:rollup([r for r in rows if r["group"]==group])
                         for group in dict.fromkeys(r["group"] for r in rows)}
    for name, data in [("scored", rows),("summary",summary)]:
        path = root/(name+".json")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2)+"\n")
        tmp.replace(path)
    with (root/"attempts.csv").open("w", newline="") as out:
        fields = ["id","case","repeat","group","role","sid","status","reason","seconds","resumed","sent","queries",
                  "failed_reads","rejections","tool_errors","cost"]
        writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({**row,"reason":row["reason"][:350]})
    print(json.dumps({k:v for k,v in summary.items() if k != "groups"}))


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    export(parser.parse_args().root)
