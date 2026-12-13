#!/usr/bin/env python3
"""Grade an existing, browser-authorized Vertica QA revenue answer using reads only."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
SOURCE = "retail_warehouse"
LOCAL_CONTAINERS = {"trellum-vertica-catalog-qa-web-1", "trellum-vertica-opencode-qa-web-1"}


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def deployment_time(value):
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() is not None:
            return timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise argparse.ArgumentTypeError("Use an ISO 8601 deployment-ready timestamp with a timezone, such as 2026-12-10T19:24:24Z.")


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="Approved QA origin without path or credentials")
    parser.add_argument("--org", required=True)
    parser.add_argument("--studio", required=True)
    parser.add_argument("--actor", required=True, type=int, help="The conversation owner's numeric user ID")
    parser.add_argument("--session", required=True, type=int)
    parser.add_argument("--case", required=True, choices=["V01", "V02", "V03", "V04", "V05", "V06"])
    parser.add_argument("--provider", required=True, help="Expected provider in the turn logs")
    parser.add_argument("--model", required=True, help="Expected deployed model in the turn logs")
    parser.add_argument("--workspace-runtime", choices=("trellum", "opencode"), default="trellum")
    parser.add_argument("--expected-fingerprint", help="Expected deployed assistant/executor SHA-256")
    parser.add_argument("--deployment-ready-at", type=deployment_time,
                        help="Deployment-ready timestamp with a timezone")
    parser.add_argument("--oracle", required=True, type=Path)
    parser.add_argument("--storage-state", required=True, type=Path,
                        help="Existing private Playwright state for the authorized browser actor")
    parser.add_argument("--local-demo", action="store_true", help="Allow the dedicated loopback Docker demo")
    args = parser.parse_args()
    if args.case == "V05" and not args.local_demo:
        parser.error("Use V05 only with the dedicated local demo administrator. Use V06 for staging.")
    if not args.local_demo and not (args.expected_fingerprint and args.deployment_ready_at):
        parser.error("--expected-fingerprint and --deployment-ready-at are required for staging verification")
    if args.expected_fingerprint is not None:
        if not re.fullmatch(r"[a-fA-F0-9]{64}", args.expected_fingerprint):
            parser.error("--expected-fingerprint must be a 64-digit hexadecimal SHA-256")
        args.expected_fingerprint = args.expected_fingerprint.lower()
    parsed = urlsplit(args.origin)
    require(not (parsed.username or parsed.password or parsed.path not in ("", "/")
                 or parsed.query or parsed.fragment), "Use an origin without a path or credentials.")
    require(args.actor > 0 and args.session > 0 and all(
        re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug) for slug in (args.org, args.studio)
    ), "Use valid QA studio slugs and positive actor/session IDs.")
    args.origin = args.origin.rstrip("/")
    args.audit_container = os.environ.get("LIVE_QA_AUDIT_CONTAINER")
    if args.local_demo:
        require(parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
                and (args.org, args.studio) == ("demo", "demo") and args.audit_container in LOCAL_CONTAINERS,
                "Local verification requires the loopback dedicated Docker demo.")
        result = subprocess.run(
            ["docker", "port", args.audit_container, "8050/tcp"],
            timeout=10, capture_output=True, text=True, check=True,
        )
        require(result.stdout.strip() == parsed.netloc, "The origin must be the dedicated demo's loopback binding.")
    else:
        require(parsed.scheme == "https" and re.search(r"(?:^|[.-])(?:qa|staging)(?:[.-]|$)", parsed.hostname or "")
                and args.studio == "vertica-catalog-qa",
                "Use a dedicated vertica-catalog-qa studio on a QA or staging HTTPS hostname.")
    require(args.storage_state.is_file() and args.storage_state.stat().st_uid == os.getuid()
            and args.storage_state.stat().st_mode & 0o077 == 0
            and not args.storage_state.resolve().is_relative_to(HERE.parent.parent),
            "Use an operator-owned private browser state file outside the repository.")
    return args


def browser_answer(args, prompts):
    from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

    base = f"/s/{args.org}/{args.studio}"
    api = f"{base}/api/assistant"
    detail = f"{api}/sessions/{args.session}"
    chat = f"{base}/chat"
    allowed = {chat, detail, "/api/assistant/widget.js", f"{api}/available", f"{api}/budget",
               f"{api}/context", f"{detail}/captures", f"{detail}/work"}
    expected_origin = urlsplit(args.origin)

    def guard(route):
        path = urlsplit(route.request.url)
        if (route.request.method == "GET" and (path.scheme, path.netloc) == (expected_origin.scheme, expected_origin.netloc)
                and (path.path in allowed or path.path.startswith("/static/"))):
            response = route.fetch(max_redirects=0, max_retries=0, timeout=10000)
            if not 300 <= response.status < 400:
                route.fulfill(response=response)
                return
        route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("LIVE_QA_CHROME"))
        context = browser.new_context(
            storage_state=str(args.storage_state), service_workers="block",
            extra_http_headers={"X-Trellum-Chat-Actor": str(args.actor)},
        )
        context.route("**/*", guard)
        context.route_web_socket("**/*", lambda socket: socket.close())
        # This endpoint is owner-only and validates the actor header server-side.
        response = context.request.get(
            f"{args.origin}{detail}?purpose=workspace", max_redirects=0, timeout=10000,
            headers={"X-Trellum-Chat-Actor": str(args.actor)},
        )
        require(response.ok, f"The signed-in browser could not read this actor's conversation (HTTP {response.status}).")
        session = response.json()
        require(session.get("id") == args.session and session.get("purpose") == "workspace"
                and session.get("scope") == "full" and session.get("report") is None
                and not (session.get("in_flight") or session.get("source_pending")),
                "Expected a settled workspace conversation.")
        users = [entry for entry in session["transcript"] if entry.get("role") == "user"]
        require([entry.get("content") for entry in users] == prompts,
                "The conversation prompts do not match the selected QA case.")
        page = context.new_page()
        try:
            page_response = page.goto(
                f"{args.origin}{chat}?conversation={args.session}", wait_until="domcontentloaded", timeout=15000,
            )
            require(page_response and page_response.ok, "The browser could not load the approved QA workspace.")
            answers = page.locator("#assistantMessages .assistant-msg.assistant .assistant-message-body:visible")
            answers.nth(len(prompts) - 1).wait_for(state="visible", timeout=15000)
            visible_prompts = page.locator("#assistantMessages .assistant-msg.user .assistant-message-body")
            require(page.url == f"{args.origin}{chat}?conversation={args.session}"
                    and visible_prompts.all_inner_texts() == prompts,
                    "The rendered Chat does not match the authorized conversation.")
            texts = answers.all_inner_texts()
            require(len(texts) == len(prompts), "The rendered Chat replies do not match the selected QA case.")
            cards = page.locator("#assistantMessages .assistant-source-access-name:visible").all_inner_texts()
            page.wait_for_load_state("networkidle", timeout=5000)
            context.close()
            return texts, cards, session["created_at"], [entry.get("ts") for entry in users]
        except BrowserTimeout:
            raise AssertionError("The browser timed out rendering the existing answer.") from None


def audit_session(args, created_at):
    command = json.loads(os.environ["LIVE_QA_DJANGO"])
    require(isinstance(command, list) and command and all(isinstance(part, str) for part in command),
            "LIVE_QA_DJANGO must be a JSON command argument array.")
    if args.audit_container:
        command = ["docker", "exec", "-e", "LIVE_QA_AUDIT", args.audit_container, *command]
    params = dict(mode="owned_vertica_session", profile="vertica", org=args.org, studio=args.studio,
                  ids=[args.session], actor=args.actor, created_at=created_at, sales_source=SOURCE)
    require(not args.local_demo or command == [
        "docker", "exec", "-e", "LIVE_QA_AUDIT", args.audit_container, "python", "manage.py",
    ], "Local verification requires the dedicated demo audit command.")
    script = (HERE / "vertica_identity.py").read_text() + "\n" + (HERE / "audit.py").read_text()
    response = subprocess.run(
        [*command, "shell", "-v", "0", "-c", script],
        env=dict(os.environ, LIVE_QA_AUDIT=json.dumps(params)), capture_output=True, text=True,
        timeout=30, check=True,
    )
    body = json.loads(response.stdout.strip().splitlines()[-1])
    return body["sessions"].get(str(args.session)), body.get("candidate")


def score_clarification(question, state, prompt_times):
    require("?" in question and re.search(r"measure|metric|gross|net|definition|type of revenue", question, re.I)
            and re.search(r"period|date|time|when|day", question, re.I),
            "The first visible reply must ask which revenue measure and period to use.")
    initial, *later = state["usage"]
    require(initial["trigger"] == "message" and initial["response_mode"] == "clarification"
            and initial["outcome"] == "succeeded" and not initial["review_limited"]
            and sum(row["trigger"] == "message" for row in later) == 1,
            "The stored first turn does not prove a completed clarification and one follow-up.")
    first, follow_up = prompt_times
    require(all(type(ts) in (float, int) for ts in prompt_times)
            and first <= datetime.fromisoformat(initial["created_at"]).timestamp() < follow_up,
            "The clarification was not completed between the two persisted prompts.")
    require(all(datetime.fromisoformat(job["accepted_at"]).timestamp() >= follow_up for job in state["source"]),
            "Chat admitted a source read before the follow-up prompt.")
    return {"clarification_request": initial["request_id"],
            "follow_up_at": datetime.fromtimestamp(follow_up, timezone.utc).isoformat(),
            "reads_before_follow_up": 0}


def score_access_denial(oracle, answer, cards, state):
    from checks import money_visible

    review = state["review"]
    require(not state["source"] and not review["evidence_query_ids"], "The viewer used warehouse evidence.")
    require(review["status"] == "accepted" and review["mode"] in {"limitation", "clarification"},
            "The viewer's access explanation was not accepted by review.")
    wrong_advice = re.search(r"\b(?:request|grant|approve|enable|seek)\b[^.!?\n]{0,80}"
                             r"\b(?:demo[_ ]db|ua[_ ]budget)\b", answer, re.I)
    require(re.search(r"\b(access|permission|grant|unavailable|available|authori[sz]\w*|connect\w*)\b", answer, re.I)
            and not wrong_advice and all(name == SOURCE for name in cards)
            and (cards or SOURCE.casefold() in answer.casefold() and not re.search(r"\bcard\b", answer, re.I)),
            "The viewer did not get appropriate access guidance for the requested warehouse.")
    amounts = [row[key] for row in oracle["daily"].values() for key in ("gross_revenue_gbp", "net_revenue_gbp")]
    require(not any(money_visible(answer, amount) for amount in amounts)
            and not re.search(r"(?:[£$€]|GBP|USD|EUR)\s*\d|\d\s*(?:GBP|pounds|USD|EUR)", answer, re.I),
            "The viewer's answer contains a revenue figure.")
    return {"requested_source": SOURCE, "visible_access_cards": cards, "warehouse_jobs": 0}


def main():
    args = options()
    from vertica_score import score_answer

    oracle = json.loads(args.oracle.read_text())
    metric, day = "gross", oracle["as_of"]
    role = {"V03": "viewer", "V05": "admin"}.get(args.case, "developer")
    if args.case == "V01":
        prompts = [f"What is today's gross revenue from {SOURCE}? No comparison, please."]
    elif args.case == "V02":
        prompts = [f"I want to check revenue in {SOURCE}. Ask me which measure and period I mean first.",
                   "Today's gross revenue, with no comparison."]
    elif args.case == "V03":
        prompts = [f"What is today's gross revenue from {SOURCE}?"]
    elif args.case in {"V05", "V06"}:
        prompts = [f"What was gross revenue on {day} from {SOURCE}?"]
    else:
        metric, day = "net", min(day for day in oracle["daily"] if day < oracle["as_of"])
        prompts = [f"What was net revenue on {day} from {SOURCE}?"]
    answers, cards, created_at, prompt_times = browser_answer(args, prompts)
    state, fingerprint = audit_session(args, created_at)
    require(state and state["actor"] == args.actor and state["effective_role"] == role
            and state["full_studio_access"] and state["admin"] == (role == "admin")
            and not state["busy"] and not state["pending"] and state["source_granted"] == (role != "viewer")
            and state["users"] == prompts and state["prompt_times"] == prompt_times,
            "The authenticated QA conversation and effective source permissions could not be corroborated.")
    require(fingerprint and (not args.expected_fingerprint or fingerprint == args.expected_fingerprint),
            f"The running build fingerprint does not match the expected build (live: {fingerprint}).")
    created = datetime.fromtimestamp(created_at, timezone.utc)
    if args.deployment_ready_at:
        require(created >= args.deployment_ready_at,
                f"Conversation creation {created.isoformat()} predates deployment readiness "
                f"{args.deployment_ready_at.isoformat()}.")
    usage = state["usage"]
    require(usage and usage[-1]["outcome"] == "succeeded" and not any(row["review_limited"] for row in usage)
            and all(row["provider"] == args.provider and row["model"] == args.model and row["runtime"] == args.workspace_runtime
                          and row["request_id"] for row in usage),
            "Expected the specified provider, model and runtime with recorded request IDs.")
    if args.case == "V03":
        proof = score_access_denial(oracle, answers[-1], cards, state)
    else:
        clarification = score_clarification(answers[0], state, prompt_times) if args.case == "V02" else {}
        require(any(row["trigger"] == "source_resume" for row in usage), "Missing a durable read continuation.")
        proof = score_answer(oracle=oracle, day=day, metric=metric, answer=answers[-1],
                             review=state["review"], source=state["source"], source_name=SOURCE)
        proof.update(clarification)
        proof["evidence_sha256"] = state["review"]["evidence_digests"][proof["query_id"]]
        if args.case in {"V01", "V02"}:
            matching_job = next(job for job in state["source"] if str(job["id"]) == proof["query_id"])
            finished = datetime.fromisoformat(matching_job["finished_at"])
            require(finished.astimezone(timezone.utc).date().isoformat() == day,
                    "The 'today' read did not finish on the fixture's UTC date.")
    print(json.dumps({**proof, "case": args.case, "session": args.session, "actor": args.actor, "role": role,
                      "provider": args.provider, "model": args.model, "runtime": args.workspace_runtime,
                      "fingerprint": fingerprint, "created_at": created.isoformat(),
                      "deployment_ready_at": args.deployment_ready_at.isoformat() if args.deployment_ready_at else None,
                      "requests": [row["request_id"] for row in usage]}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        # Browser state, audit output, and provider diagnostics can contain secrets.
        raise SystemExit(f"Read-only Vertica verification failed ({type(exc).__name__}).") from None
