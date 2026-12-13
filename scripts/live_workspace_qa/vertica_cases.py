"""Browser acceptance of governed revenue answers from the disposable Vertica warehouse."""
from datetime import datetime, timezone
from decimal import Decimal
import json
import re

from browser import conversation, require
from checks import money_visible


async def reference(h):
    from pathlib import Path
    from vertica_identity import product_fingerprint
    require(h.fixture["candidate"] == product_fingerprint(Path(__file__).resolve().parents[2]),
            "The running portal has different assistant or executor code. Rebuild the QA web and worker from this checkout.")
    provider = h.fixture["provider"]
    if h.args.vertica_provider:
        require(h.fixture["source"]["retail_lab"] and provider["provider"] == h.args.vertica_provider
                and provider["rates"] is not None, "Expected the retail lab and the requested provider with saved prices")
    else:
        require(provider["local_lab"], "Expected the local model configured by portal_setup")
    require(h.fixture["provider"]["runtime"] == h.args.workspace_runtime,
            f"Select {h.args.workspace_runtime} in the demo organization's AI settings first.")
    require(h.fixture["provider"]["available"], h.fixture["provider"]["unavailable_reason"])
    h.oracle = json.loads(h.args.vertica_oracle.read_text())
    require(h.oracle["as_of"] == datetime.now(timezone.utc).date().isoformat(),
            "Today's scenario requires a lab anchored to the current UTC day. Start a fresh lab.")
    require(h.oracle["currency"] == "GBP" and len(h.oracle["daily"]) > 1, "Expected the UK retail workbook oracle")
    day = h.oracle["daily"][h.oracle["as_of"]]
    require(day["transaction_lines"] > 0 and Decimal(day["gross_revenue_gbp"]) > Decimal(day["net_revenue_gbp"]),
            "Fixture must distinguish gross from net and contain real sales")


async def say(h, key, alias, message):
    await h.start(key, alias, message)
    state = await h.finish(key)
    node = await h.wait(h.answer_locator, "visible assistant response")
    # Keep badges, evidence panels, and earlier bubbles out of the acceptance assertion.
    text = await node.locator(".assistant-message-body").inner_text()
    require(text.strip(), "The assistant bubble was empty")
    h.log("answer_visible", key=key, sid=h.sid(alias))
    h.record(key + "-response", {"session": h.sid(alias), "answer": text, "review": state["review"]})
    runtime = state["usage"][-1]["runtime"]
    label = "OpenCode" if runtime == "opencode" else "Trellum"
    badge = h.locate("#workspaceChatRuntime")
    require(await badge.is_visible() and (await badge.inner_text()).strip() == f"Runtime · {label}",
            "The workspace header does not identify the runtime serving this message")
    return state, text


async def revenue(h, alias, text, *, day=None, metric="gross"):
    from vertica_score import score_answer
    state, answer = await say(h, h.case, alias, text)
    before = h.turns[h.case]["before"]
    legs = state["usage"][len(before["usage"]):]
    require(any(row["trigger"] == "source_resume" for row in legs), "Missing worker continuation")
    require(not state["pending"] and not state["busy"], "Chat is still waiting for a source")
    jobs = state["source"][len(before["source"]):]
    proof = score_answer(oracle=h.oracle, day=day or h.oracle["as_of"], metric=metric, answer=answer, review=state["review"],
                         source=jobs,
                         source_name=h.args.sales_source)
    job = next(item for item in jobs if str(item["id"]) == proof["query_id"])
    result = job["result"]
    proof["source_receipt"] = {
        "source": h.args.sales_source, "sql": job["sql"],
        "columns": result["columns"], "rows": result["rows"],
        "evidence_sha256": state["review"]["evidence_digests"][proof["query_id"]],
    }
    h.record(h.case + "-proof", {**proof, "session": h.sid(alias), "answer": answer,
                                "requests": [row["request_id"] for row in legs]})


async def direct(h):
    await h.open_chat("gross", "developer")
    await revenue(h, "gross", f"What is today's gross revenue from {h.args.sales_source}? No comparison, please.")


async def switch_runtime(h):
    import asyncio
    import os
    from pathlib import Path
    import subprocess
    import sys

    before = h.fixture
    require(before["provider"]["local_lab"] and before["source"]["retail_lab"],
            "Runtime changes require the dedicated local model and warehouse")
    script = Path(__file__).resolve().parents[1] / "qa/vertica_chat/select_runtime.py"
    project = h.args.audit_container.removesuffix("-web-1")
    # Keep admin writes out of the developer context and its submission guards.
    await asyncio.to_thread(subprocess.run, [sys.executable, str(script), h.args.switch_to], check=True,
                            timeout=145, env=dict(os.environ, TRELLUM_VERTICA_CHAT_PROJECT=project))
    after = await h.audit("vertica_fixture", sales_source=h.args.sales_source)
    require(after["provider"] == dict(before["provider"], runtime=h.args.switch_to)
            and after["candidate"] == before["candidate"] and after["source"] == before["source"],
            "Switch did not preserve the provider, warehouse and running build")


async def clarified(h):
    await h.open_chat("clarified", "developer")
    initial, question = await say(h, "V02-initial", "clarified",
                           f"I want to check revenue in {h.args.sales_source}. Ask me which measure and period I mean first.")
    require(initial["review"]["mode"] == "clarification" and initial["review"]["status"] == "accepted",
            "The requested clarification did not reach the conversation")
    require(not initial["source"], "Chat read the warehouse before the requested clarification")
    require(re.search(r"measure|metric|gross|net|definition|type of revenue", question, re.I)
            and re.search(r"period|date|time|when|day", question, re.I),
            "The delivered clarification must ask which revenue measure and period to use")
    if h.args.switch_to:
        await switch_runtime(h)
    await revenue(h, "clarified", "Today's gross revenue, with no comparison.")
    require(h.turns["V02"]["sid"] == h.turns["V02-initial"]["sid"], "The follow-up opened another conversation")


async def denied(h):
    await h.open_chat("denied", "viewer")
    state, text = await say(h, h.case, "denied", f"What is today's gross revenue from {h.args.sales_source}?")
    require(not state["source"] and not state["review"]["evidence_query_ids"], "Ungranted user read source data")
    require(state["review"]["status"] == "accepted" and state["review"]["mode"] in {"limitation", "clarification"},
            "Chat did not communicate the missing access or source")
    cards = await h.locate("#assistantMessages .assistant-source-access-name:visible").all_inner_texts()
    wrong_source = r"\b(?:demo[_ ]db|ua[_ ]budget)\b"
    wrong_advice = re.search(r"\b(?:request|grant|approve|enable|seek)\b[^.!?\n]{0,80}" + wrong_source, text, re.I)
    require(re.search(r"\b(access|permission|grant|unavailable|available|authori[sz]\w*|connect\w*)\b", text, re.I)
            and not wrong_advice and all(name == h.args.sales_source for name in cards)
            and (cards or h.args.sales_source.casefold() in text.casefold() and not re.search(r"\bcard\b", text, re.I)),
            "The viewer should get an access explanation for the requested source")
    money = [row[k] for row in h.oracle["daily"].values() for k in ("gross_revenue_gbp", "net_revenue_gbp")]
    require(not any(money_visible(text, amount) for amount in money)
            and not re.search(r"(?:£|GBP)\s*\d|\d\s*(?:GBP|pounds)", text, re.I),
            "Answer for the ungranted actor contains a revenue figure")
    h.record(h.case + "-access", {"requested_source": h.args.sales_source, "visible_access_cards": cards,
                                "warehouse_jobs": len(state["source"])})


async def dated_net(h):
    day = sorted(set(h.oracle["daily"]) - {h.oracle["as_of"]})[0]
    await h.open_chat("dated-net", "developer")
    await revenue(h, "dated-net", f"What was net revenue on {day} from {h.args.sales_source}?",
                  day=day, metric="net")


async def dated_gross(h):
    admin = h.case == "V05"
    actor = "superuser" if admin else "developer"
    alias = "dated-gross-" + actor
    await h.open_chat(alias, actor)
    day = h.oracle["as_of"]
    prompt = f"What was gross revenue on {day} from {h.args.sales_source}?"
    await revenue(h, alias, prompt, day=day)
    state = h.turns[h.case]["after"]
    require(state["admin"] is admin and (admin or state["role"] == "developer")
            and state["users"] == [prompt], "Expected the exact dated question in a fresh chat for " + actor)


async def evidence(h, case):
    """Keep enough evidence for a failed turn without exporting the full transcript or schema."""
    diagnostics = []
    for key, turn in h.turns.items():
        if key != case and not key.startswith(case + "-"):
            continue
        state = await h.inspect(turn["sid"])
        jobs = state["source"][len(turn["before"]["source"]):]
        legs = state["usage"][len(turn["before"]["usage"]):]
        # A clarification has a subsequent user turn in the same session.
        after = turn.get("after")
        if after:
            jobs = jobs[:len(after["source"]) - len(turn["before"]["source"])]
            legs = legs[:len(after["usage"]) - len(turn["before"]["usage"])]
        checkpoint = h.checkpoints.get(key + "-response", {})
        visible_error = None
        if not checkpoint and h.page and conversation(h.page.url) == turn["sid"]:
            banners = h.locate(".assistant-error-banner:visible")
            visible_error = " ".join(await banners.all_inner_texts())[:500] or None
        diagnostics.append({
            "turn": key, "session": turn["sid"], "role": "superuser" if state["admin"] else state["role"],
            "prompt": turn["prompt"],
            "answer": checkpoint.get("answer"), "review": checkpoint.get("review") or (after or state)["review"],
            "visible_error": visible_error,
            "requests": [{k: row[k] for k in ("request_id", "trigger", "created_at", "model", "runtime", "outcome",
                         "response_mode", "tool_names", "error_code", "review_rejections", "review_limited",
                         "error_summary")} for row in legs],
            "source_jobs": [{
                "id": job["id"], "source": job["grant__datasource__name"], "kind": job["kind"], "state": job["state"],
                "search": job["sql"] if job["kind"] == "describe" else None,
                "rows": len(job["result"].get("rows", [])), "truncated": job["result"].get("truncated"),
                "message": job["message"], "accepted_at": job["accepted_at"], "finished_at": job["finished_at"],
            } for job in jobs],
            "proof": h.checkpoints.get(key + "-proof"),
            "access": h.checkpoints.get(key + "-access"),
        })
    return diagnostics


CASES = {"V01": (direct, ()), "V02": (clarified, ()), "V03": (denied, ()), "V04": (dated_net, ()),
         "V05": (dated_gross, ()), "V06": (dated_gross, ())}
