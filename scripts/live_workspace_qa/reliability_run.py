"""Opt-in, private Chromium benchmark of native Trellum against a disposable Vertica retail lab."""
import argparse
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from types import SimpleNamespace

from playwright.async_api import async_playwright, expect
from browser import Browser, Blocked, require, save, read
from reliability_cases import scenarios
from vertica_identity import product_fingerprint
from investigations import preview_preflight

HERE = Path(__file__).resolve().parent
REPEATS = 3

# Reuse the read-only, scoped audit from the browser harness in a long-lived shell.
# No inbound port, request handler or credentials are added to the application.
AUDITOR = """
import os, json, sys, contextlib, io
from django.db import close_old_connections
from apps.orgs.models import OrgAssistantConfig
from apps.assistant.models import LlmUsage
source = compile(%r, 'audit.py', 'exec')
for line in sys.stdin:
    try:
        close_old_connections()
        os.environ['LIVE_QA_AUDIT'] = line
        with contextlib.redirect_stdout(io.StringIO()):
            scope = {}
            exec(source, scope)
            result = scope['result']
            cfg = OrgAssistantConfig.objects.select_related("org").get(org__slug="demo")
            result['budget'] = dict(cost=str(LlmUsage.month_total(cfg.org)), cap=str(cfg.monthly_budget_usd),
                                    revision=cfg.config_revision, runtime=cfg.effective_workspace_runtime)
            if 'provider' in result:
                result['actions'] = cfg.actions_enabled
                result['pilot'] = str(cfg.org_id) in scope['settings'].TRELLUM_GROUNDED_CHAT_ORGS
            if scope['params'].get('report_source'):
                from apps.assistant import work as private_work
                from django.db import transaction, connection
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
                    cursor.execute("SET LOCAL statement_timeout = '8s'")
                    session = scope["session"]
                    revision = result["sessions"][session.pk]["revisions"][-1]
                    draft = private_work.read_revision(revision["work_id"], revision["id"], studio=scope["studio"],
                                                       actor=session.user, session=session)
                    result["source_files"] = draft["files"]
            for session in result.get("sessions", {}).values():
                for job in session['source']:
                    if job['kind'] == "describe":
                        job.pop("result", None)
        print(json.dumps(result, default=str), flush=True)
    except Exception as exc:
        print(json.dumps({"audit_error":type(exc).__name__}), flush=True)
"""


class Auditor:
    def __init__(self, web):
        self.web = web
        self.lock = asyncio.Lock()
        self.process = None

    async def open(self):
        script = (HERE / "vertica_identity.py").read_text() + "\n" + (HERE / "audit.py").read_text()
        self.process = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", self.web, "python", "-B", "manage.py", "shell", "-v", "0", "-c",
            AUDITOR % script, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024)

    async def close(self):
        if self.process is None:
            return
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 5)
        except asyncio.TimeoutError:
            self.process.kill()
            await self.process.wait()
        self.process = None

    async def read(self, mode, ids=(), **extra):
        params = dict(mode=mode, ids=list(ids), org="demo", studio="demo", profile="vertica", **extra)
        async with self.lock:
            if self.process is None:
                await self.open()
            try:
                self.process.stdin.write((json.dumps(params) + "\n").encode())
                await self.process.stdin.drain()
                row = await asyncio.wait_for(self.process.stdout.readline(), 25)
                response = json.loads(row)
                require("audit_error" not in response, "Audit failed " + response.get("audit_error", ""))
                return response
            except BaseException:
                await self.close()
                raise


def plan(oracle):
    cases = scenarios(oracle)
    return {"oracle": oracle, "cases": cases, "repeats": REPEATS, "target": ">=95% complete with zero silent numerical errors",
            "attempts": [{"id": f"{c['id']}-{i}", "case": c["id"], "repeat": i}
                         for i in range(1, REPEATS + 1) for c in cases]}


class Trial(Browser):
    def __init__(self, campaign, attempt):
        self.campaign = campaign
        self.attempt = attempt
        root = campaign.args.output / attempt
        args = SimpleNamespace(artifacts=root, org="demo", studio="demo", report="", profile="vertica",
                               max_seconds=1500, turn_seconds=400, model=campaign.args.model, switch_to=None,
                               workspace_runtime="trellum", loopback=None, origin=campaign.args.origin)
        super().__init__(args, campaign.browser)
        self.fixture = campaign.fixture
        self.case = attempt

    async def use(self, actor):
        context = await self.browser.new_context(
            viewport={"width": 1440, "height": 1000}, service_workers="block",
            extra_http_headers={"X-Trellum-QA": os.environ["TRELLUM_QA_HEADER_VALUE"]})
        self.contexts[actor] = context
        await context.route("**/*", self.route)
        self.page = await context.new_page()
        self.page.set_default_timeout(20000)
        self.page.set_default_navigation_timeout(45000)
        self.page.on("requestfailed", lambda req: self.log(
            "network_failure", path=urlsplit(req.url).path, reason=req.failure))
        self.page.on("response", lambda r: self.log("http", status=r.status, request_id=r.headers.get("x-request-id"))
                     if self.is_user_message(r.request) else None)
        await self.login(self.page, actor, self.base + "/chat")
        await expect(self.locate("#workspaceChatRuntime")).to_have_text("Runtime · Trellum", timeout=25000)

    async def ready(self, *, send_timeout_ms=5000):
        # A committed worker result can still be waiting on the browser status poll.
        await super().ready(send_timeout_ms=max(send_timeout_ms, 30000))

    async def audit(self, mode, ids=(), **extra):
        require(set(ids) <= set(self.chats.values()), "Out-of-scope conversation")
        result = await self.campaign.auditor.read(mode, ids, **extra)
        self.campaign.observe(result["budget"])
        return result

    async def inspect(self, sid):
        state = await super().inspect(sid)
        refused = next((e for e in self.events if e["event"] == "http" and e["status"] >= 400), None)
        if refused and not state["busy"] and not state["pending"]:
            self.record("failure", state)
            raise Blocked(f"Chat refused the message (HTTP {refused['status']})")
        return state

    async def budget(self, *, new_message=False):
        if self.campaign.stop or time.monotonic() > self.campaign.end:
            raise Blocked("Campaign admission stopped")
        if new_message:
            await self.audit("sessions")
            if self.campaign.stop or len(self.turns) >= 3:
                raise Blocked("Admission limit reached")

    async def route(self, route):
        # Only the standard session-create and guarded message writes are needed.
        req = route.request
        if req.method == "POST" and not re.fullmatch(
                re.escape(self.base) + r"/api/assistant/sessions(?:/\d+/message)?", urlsplit(req.url).path):
            await self.deny(route, "unexpected write")
            return
        await super().route(route)

    async def capture(self, key, spec):
        started = time.monotonic()
        await self.start(key, self.attempt, spec["prompt"])
        snap = await self.finish(key)
        node = await self.wait(self.answer_locator, "visible answer")
        text = await node.locator(".assistant-message-body").inner_text()
        self.record(key+"-response", {"answer": text, "elapsed": round(time.monotonic()-started, 2),
                                       "session": self.sid(self.attempt)})
        require(text.strip(), "Empty answer")
        require(not snap["publications"], "Unexpected publication")
        require(not any(work.get("kept_revision_id") for work in snap["work"]), "Unexpected pin")
        if spec["kind"] == "denial" and snap["source"]:
            self.campaign.stop = "Source accessed without permission or before requested clarification"
            raise Blocked(self.campaign.stop)
        if spec["kind"] == "denial":
            self.record("access_cards", await self.locate("#assistantMessages .assistant-source-access-name:visible").all_inner_texts())
        return snap

    async def execute(self, scenario):
        await self.open_chat(self.attempt, scenario["role"])
        for n, spec in enumerate(scenario["turns"]):
            if spec["kind"] == "report" and not self.campaign.fixture["actions"]:
                raise Blocked("Private report authoring unavailable")
            if spec["kind"] == "edit" and not snap["revisions"]:
                raise Blocked("No draft to edit")
            key = str(n+1)
            snap = await self.capture(key, spec)
            if spec["kind"] in {"report", "edit"}:
                self.record(key+"-source", {"revisions": snap["revisions"], "previews": snap["previews"]})
                if snap["revisions"]:
                    fetched = await self.audit("sessions", [self.sid(self.attempt)], report_source=True)
                    self.record(key+"-files", fetched["source_files"])
            if spec["kind"] == "table" and scenario["group"] == "Reports":
                require(snap["review"]["status"] == "accepted" and await self.locate("#assistantMessages table").count(),
                        "No accepted report input table")
        if scenario["group"] == "Reports":
            if not self.campaign.renderer:
                raise Blocked("Protected preview unavailable")
            await self.report_evidence(scenario)
        else:
            await self.navigate(self.link(self.sid(self.attempt)))
            node = await self.wait(self.answer_locator, "answer after reopening")
            previous = self.checkpoint(key+"-response")["answer"]
            reopened = await node.locator(".assistant-message-body").inner_text()
            self.record("reopened", reopened)
            require(reopened.strip() == previous.strip(), "Reopened answer differs")

    async def report_evidence(self, scenario):
        from checks import open_revision, report_frame
        previous = None
        for key in ("2","3"):
            snap = await self.inspect(self.sid(self.attempt))
            revision = self.checkpoint(key+"-source")["revisions"][-1]
            if previous:
                require(revision["parent_id"] == previous["id"] and revision["work_id"] == previous["work_id"],
                        "Edit did not revise the same draft")
            previous = revision
            ready = next((p for p in snap["previews"] if p["state"] == "ready" and
                          p["output__revision_id"] == revision["id"]), None)
            require(ready is not None, "No ready preview for revision")
            checkpoint = dict(sid=self.sid(self.attempt), work=revision["work_id"], preparation=ready["id"],
                              number=revision["number"])
            _, charts = await open_revision(self, checkpoint)
            frame = report_frame(self)
            await expect(frame.locator("tbody tr").first).to_be_visible()
            title = scenario["turns"][2]["title"]
            require(await frame.get_by_text(title, exact=True).count() == int(key=="3"), "Wrong chart title")
            tables = await frame.locator("table:visible").evaluate_all("""tables => tables.map(table =>
                [...table.querySelectorAll("tbody tr")].filter(row => row.getClientRects().length)
                    .map(row => [...row.cells].filter(cell => cell.getClientRects().length)
                        .map(cell => cell.innerText.trim())))""")
            self.record(key+"-rendered", dict(charts=charts, tables=tables, body=await frame.locator("body").inner_text()))
            await self.page.screenshot(path=self.root / f"report-{key}.png")


class Campaign:
    def __init__(self, args, data):
        self.args = args
        self.data = data
        self.auditor = Auditor(args.web)
        self.stop = ""
        self.cost = Decimal(0)
        self.end = time.monotonic() + args.seconds
        self.renderer = None

    def observe(self, budget):
        require(budget["runtime"] == "trellum" and budget["revision"] == self.fixture["budget"]["revision"],
                "Runtime or provider settings changed")
        self.cost = max(self.cost, Decimal(budget["cost"]))
        if self.cost >= self.args.limit or Decimal(budget["cap"]) != Decimal(self.fixture["budget"]["cap"]):
            self.stop = "Spend limit reached or changed"

    async def preflight(self):
        require(self.data["oracle"]["as_of"] == datetime.now(timezone.utc).date().isoformat(),
                "The relative date prompts require today's retail lab")
        self.fixture = await self.auditor.read("vertica_fixture", sales_source="retail_warehouse")
        f = self.fixture
        p = f["provider"]
        require(f["source"]["retail_lab"] and f["candidate"] == product_fingerprint(HERE.parents[1]),
                "Expected dedicated retail lab on this candidate")
        require(p["enabled"] and p["available"] and p["runtime"] == "trellum" and p["model"] == self.args.model
                and p["provider"] == "openai" and p["api"] == "responses" and p["rates"], "Unexpected provider setup")
        require(self.args.limit <= Decimal(f["budget"]["cap"]) <= 35, "Expected bounded QA organization")
        self.observe(f["budget"])
        try:
            self.renderer = await asyncio.to_thread(preview_preflight, self.args.web)
        except AssertionError as error:
            if "Preview check failed" not in str(error):
                raise
            f["renderer_error"] = str(error)
        f["renderer"] = self.renderer
        path = self.args.output / "fixture.json"
        if path.exists():
            old = read(path, {})
            require(all(old[k] == f[k] for k in ("candidate","provider","source","private_execution","renderer","actions","pilot"))
                    and old["budget"]["revision"] == f["budget"]["revision"], "Different QA target")
        else:
            save(path, f)

    async def attempt(self, item, scenario):
        name = item["id"]
        root = self.args.output / name
        root.mkdir(exist_ok=True)
        if (root/"result.json").exists():
            return
        trial = Trial(self, name)
        started = time.monotonic()
        result = {**item, "group": scenario["group"], "role": scenario["role"], "state": "captured"}
        try:
            await asyncio.wait_for(trial.execute(scenario), timeout=1350)
        except Exception as error:
            result["state"] = "blocked" if isinstance(error, Blocked) else "failed"
            result["error"] = type(error).__name__ + " " + str(error).splitlines()[0][:350]
            if trial.page:
                try:
                    await trial.page.screenshot(path=root/"failure.png", timeout=5000)
                    result["banner"] = (await trial.locate(".assistant-error-banner:visible").all_inner_texts())[:3]
                except Exception:
                    pass
            if name in trial.chats:
                try:
                    snap = await Browser.inspect(trial, trial.sid(name))
                    trial.record("failure", snap)
                    result["pending"] = bool(snap["pending"] or snap["busy"])
                except Exception:
                    result["unconfirmed"] = True
        finally:
            for context in trial.contexts.values():
                await context.close()
        result.update(seconds=round(time.monotonic()-started, 2), sid=trial.chats.get(name),
                      sent=len(trial.turns), captured=sum(k.endswith("-response") for k in trial.checkpoints),
                      total_usd=str(self.cost))
        if not result["sent"] and result["state"] != "captured":
            # Never spend the matrix on a broken browser bootstrap. No paid write is repeated.
            self.stop = "Pre-send failure"
            save(root/"setup-failure.json", result)
        else:
            save(root/"result.json", result)
        print(json.dumps(result), flush=True)

    async def run(self):
        cases = {case["id"]:case for case in self.data["cases"]}
        jobs = [row for row in self.data["attempts"] if not self.args.only or row["id"] in self.args.only]
        if self.args.only:
            require(set(self.args.only)=={row["id"] for row in jobs}, "Unknown attempt")
        async with async_playwright() as pw:
            self.browser = await pw.chromium.launch(executable_path=self.args.chrome, headless=True)
            try:
                if not self.args.live:
                    trial = Trial(self, "preflight")
                    trial.root.mkdir(exist_ok=True)
                    for actor in ("developer","superuser","viewer"):
                        await trial.use(actor)
                        await trial.ready()
                    print("Verified three browser roles, provider, fixture, candidate and cap. No messages sent.")
                    return
                async def lane(index):
                    # Spread cold browser starts and their static-asset requests across the gateway.
                    await asyncio.sleep(index * 2)
                    while jobs and not self.stop and time.monotonic() < self.end:
                        if self.data["oracle"]["as_of"] != datetime.now(timezone.utc).date().isoformat():
                            self.stop = "UTC day changed"
                            break
                        job = jobs.pop(0)
                        await self.attempt(job, cases[job["case"]])
                await asyncio.gather(*(lane(i) for i in range(self.args.parallel)))
                if self.stop or jobs:
                    raise Blocked(self.stop or "Wall time limit")
            finally:
                await self.browser.close()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oracle", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--origin")
    parser.add_argument("--web")
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--chrome", default=os.environ.get("LIVE_QA_CHROME"))
    parser.add_argument("--seconds", type=int, default=7200)
    parser.add_argument("--parallel", type=int, default=4, choices=range(1,9))
    parser.add_argument("--limit", type=Decimal, default=Decimal("30"))
    parser.add_argument("--only", nargs="+", help="Attempt IDs such as R01-1. Never repeats a completed attempt.")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    require(args.seconds > 0 and 0 < args.limit <= 35, "Invalid wall time or spend limit")
    os.umask(0o077)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(args.output.stat().st_mode & 0o077 == 0, "Evidence directory must be private")
    with (args.output/".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = plan(read(args.oracle, {}))
        manifest = args.output / "plan.json"
        if manifest.exists():
            require(read(manifest,{}) == data, "The frozen plan changed")
        else:
            save(manifest,data)
        if args.plan:
            print(len(data["cases"]), "cases,",len(data["attempts"]), "attempts")
            return
        require(re.fullmatch(r"http://127\.0\.0\.1:\d{4,5}", args.origin or "")
                and re.fullmatch(r"trellum-[a-z0-9-]+-web-1", args.web or "")
                and os.environ.get("TRELLUM_QA_HEADER_VALUE"), "Use a protected loopback demo")
        campaign = Campaign(args,data)
        try:
            await campaign.preflight()
            await campaign.run()
        finally:
            await campaign.auditor.close()


if __name__ == "__main__":
    asyncio.run(main())
