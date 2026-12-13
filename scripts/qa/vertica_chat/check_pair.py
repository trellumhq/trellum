"""Verify two fresh local runtime runs and optional same-conversation switch runs."""
import argparse
import json
from pathlib import Path


def require(value, message):
    if not value:
        raise ValueError(message)


def compare(paths, repeats=()):
    reference = None
    amounts = {}
    seen_requests = set()
    seen_sessions = set()
    require(len(paths) in (2, 4), "Supply two complete runs and optionally both switches.")
    runs = [("trellum", None), ("opencode", None), ("trellum", "opencode"), ("opencode", "trellum")]
    requested = [(path, start, end, False) for path, (start, end) in zip(paths, runs)]
    for native, embedded in repeats:
        requested.extend([(native, "trellum", None, True), (embedded, "opencode", None, True)])
    for path, start, end, dated_only in requested:
        run = json.loads((path / "results.json").read_text())
        provider = run["provider"]
        failures = [key for key, case in run["cases"].items() if case["status"] != "passed"]
        require(not failures, f"{path} has unsuccessful scenarios: {', '.join(failures)}")
        require(run["profile"] == "vertica" and run["status"] == "passed" and run["within_recorded_budget"]
                and run["transport"] == "streaming_browser" and provider["local_lab"]
                and run["runtime"] == provider["runtime"] == start and run.get("switch_to") == end,
                f"{path} lacks a passing local browser run in the requested runtime")
        identity = {key: run[key] for key in ("image", "candidate", "model", "model_digest")}
        identity.update(provider=provider["provider"], api=provider["api"])
        require(all(identity.values()) and (reference is None or reference == identity),
                f"{path} uses a different image, candidate, provider or model")
        reference = identity
        expected = ["V02"] if end else ["V01", "V02", "V03", "V04", "V05", "V06"]
        if dated_only:
            expected = ["V05", "V06"]
        require(run["intended"] == expected and set(run["cases"]) == set(expected)
                and run["usage"]["forwarded_messages"] == len(expected) + int("V02" in expected),
                f"{path} is missing scenarios or includes extra sends")
        for case in expected:
            row = run["cases"][case]
            where = f"{path}/{case}"
            turns = row["chat"]
            require(row["attempt"] == 1 and row["status"] == "passed" and
                    [turn["turn"] for turn in turns] == (["V02-initial", case] if case == "V02" else [case]),
                    f"{where} needs a first-attempt pass")
            require(turns[0]["session"] and turns[0]["session"] not in seen_sessions, f"{where} lacks a fresh chat")
            seen_sessions.add(turns[0]["session"])
            for turn in turns:
                role = {"V03": "viewer", "V05": "superuser"}.get(case, "developer")
                require(turn["role"] == role, f"{where} did not use the requested persona")
                target = end if end and turn["turn"] == "V02" else start
                legs = turn["requests"]
                require(turn["session"] == turns[0]["session"] and turn["answer"] and not turn["visible_error"]
                        and turn["review"]["status"] == "accepted" and legs and legs[-1]["outcome"] == "succeeded",
                        f"{where} has incomplete conversation evidence")
                jobs = turn["source_jobs"]
                require([leg["request_id"] for leg in legs[1:]] == ["source-resume:" + job["id"] for job in jobs],
                        f"{where} has missing or unrelated source continuations")
                for index, leg in enumerate(legs):
                    request = leg["request_id"]
                    require(leg["review_limited"] is False and not leg["error_code"]
                            and leg["trigger"] == ("source_resume" if index else "message")
                            and leg["outcome"] == ("succeeded" if index == len(legs) - 1 else "paused"),
                            f"{where} has a failed, limited or unexpected request")
                    require(request and request not in seen_requests and leg["runtime"] == target
                            and leg["model"] == identity["model"], f"{where} has duplicated or mismatched requests")
                    seen_requests.add(request)
                if turn["turn"] in {"V02-initial", "V03"}:
                    require(not turn["source_jobs"] and not turn["review"]["evidence_query_ids"],
                            f"{where} read data before clarification or without a grant")
                    continue
                proof = turn["proof"]
                digest = turn["review"]["evidence_digests"].get(proof["query_id"])
                source = proof["source_receipt"]["source"]
                completed = {(job["kind"], job["id"]) for job in jobs
                             if job["state"] == "succeeded" and job["source"] == source}
                require(proof["session"] == turn["session"] and proof["query_id"] in turn["review"]["evidence_query_ids"]
                        and ("query", proof["query_id"]) in completed
                        and ("describe", proof["describe_query_id"]) in completed
                        and digest and proof["source_receipt"]["evidence_sha256"] == digest
                        and proof["requests"] == [leg["request_id"] for leg in legs]
                        and proof["answer"] == turn["answer"], f"{where} lacks a matching query receipt")
                metric = "net_revenue_gbp" if case == "V04" else "gross_revenue_gbp"
                value = (proof["day"], proof[metric], proof["currency"], proof["source_receipt"]["source"])
                if case in {"V05", "V06"}:
                    require(turn["prompt"] == f"What was gross revenue on {value[0]} from {value[3]}?",
                            f"{where} did not send the dated gross question")
                require(amounts.setdefault(metric, value) == value, f"{where} disagrees on day, amount, unit or source")
    return {**reference, "runs": len(requested), "unique_requests": len(seen_requests),
            "unique_sessions": len(seen_sessions), "measurements": amounts}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dated", nargs=2, action="append", default=[], type=Path, metavar=("TRELLUM", "OPENCODE"),
                        help="Include another pair of fresh dated-only runs. May be repeated.")
    parser.add_argument("paths", nargs="+", type=Path, help="Artifact directories in order: Trellum, OpenCode, "
                        "then optionally Trellum to OpenCode and OpenCode to Trellum")
    args = parser.parse_args()
    if len(args.paths) not in (2, 4):
        parser.error("Supply two complete runs or both complete runs and both switches.")
    try:
        print(json.dumps(compare(args.paths, args.dated), indent=2))
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
