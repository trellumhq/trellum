"""Browser actions, durable admission fences, and read-only reconciliation."""
import asyncio
import http.client
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from playwright.async_api import Error as BrowserError, expect

HERE = Path(__file__).resolve().parent
WIDTH = {"width": 1440, "height": 1000}
SESSION = re.compile(r"/api/assistant/sessions/(\d+)(?:/(.*))?$")
STREAM_ABORTS = "trellum-live-qa-stream-abort:"
OBSERVE_STREAM_ABORT = r"""
prefix => {
    const fetch = window.fetch;
    window.fetch = function (url, init) {
        const response = fetch.apply(this, arguments);
        if (typeof url !== "string" || init?.method !== "POST" || !init.signal) return response;
        const path = new URL(url, location.href);
        if (path.origin !== location.origin ||
            !/\/api\/assistant\/sessions\/\d+\/message$/.test(path.pathname)) return response;
        let message;
        try { message = JSON.parse(init.body).message; } catch { return response; }
        if (!message) return response;
        response.then(res => {
            const id = res.headers.get("x-request-id");
            if (!id || !res.ok || !res.headers.get("content-type")?.startsWith("text/event-stream")) return;
            init.signal.addEventListener("abort", () => {
                // Keep the evidence when navigation destroys this document.
                sessionStorage.setItem(prefix + id, String(Date.now()));
            }, { once: true });
        }, () => {});
        return response;
    };
}
"""
PRIVATE_WRITE = re.compile(r"(?:handoff|candidates/[^/]+/prepare|previews/[^/]+/keep|work/[^/]+/review)")


class Blocked(Exception):
    """Missing prerequisite, exhausted allowance, or unconfirmed prior action."""


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def save(path, data):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def conversation(url):
    return parse_qs(urlsplit(url).query).get("conversation", [None])[0]


class Browser:
    def __init__(self, args, browser):
        self.args = args
        self.browser = browser
        self.root = args.artifacts
        self.state_path = self.root / "state.json"
        self.base = f"/s/{args.org}/{args.studio}"
        self.published = f"{self.base}/r/{args.report}/"
        self.state = read(self.state_path, {"chats": {}, "turns": {}, "creates": {}, "checkpoints": {}})
        self.chats = self.state["chats"]
        self.turns = self.state["turns"]
        self.checkpoints = self.state["checkpoints"]
        self.contexts = {}
        self.cost = {}
        self.creation = None
        self.creation_lock = asyncio.Lock()
        self.action = None
        self.answer_prompt = None
        self.answer_occurrence = 1
        self.case = "setup"
        self.page = None
        self.dialogs = []
        self.events = []
        self.end = time.monotonic() + args.max_seconds

    def persist(self):
        save(self.state_path, self.state)

    def log(self, event, **fields):
        row = dict(time=time.time(), case=self.case, event=event, **fields)
        self.events.append(row)
        with (self.root / "browser.jsonl").open("a") as out:
            print(json.dumps(row, ensure_ascii=False), file=out)

    def record(self, name, value):
        self.checkpoints[name] = value
        self.persist()

    def checkpoint(self, name):
        if name not in self.checkpoints:
            raise Blocked(f"Missing checkpoint {name}. Run its prerequisite case in this artifact directory.")
        return self.checkpoints[name]

    async def audit(self, mode, ids=(), **extra):
        require(set(ids) <= set(self.chats.values()), "Audit attempted outside this run's QA conversations")
        params = dict(mode=mode, ids=list(ids), org=self.args.org, studio=self.args.studio,
                      report=self.args.report, target_source=self.args.target_source, profile=self.args.profile, **extra)
        env = dict(os.environ, LIVE_QA_AUDIT=json.dumps(params))
        command = json.loads(env["LIVE_QA_DJANGO"])
        if self.args.audit_container:
            command = ["docker", "exec", "-e", "LIVE_QA_AUDIT", self.args.audit_container, *command]
        script = (HERE / "audit.py").read_text()
        if mode == "vertica_fixture":
            script = (HERE / "vertica_identity.py").read_text() + "\n" + script
        try:
            result = await asyncio.to_thread(
                subprocess.run, [*command, "shell", "-v", "0", "-c", script],
                env=env, capture_output=True, text=True, timeout=30, check=True,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            detail = (exc.stderr or "").strip().splitlines() if isinstance(exc.stderr, str) else []
            raise RuntimeError(f"Read-only {mode} audit failed: {detail[-1] if detail else type(exc).__name__}") from None
        return json.loads(result.stdout.strip().splitlines()[-1])

    async def inspect(self, sid):
        data = (await self.audit("sessions", [sid]))["sessions"][sid]
        self.cost[sid] = data
        return data

    async def usage(self):
        self.cost = (await self.audit("sessions", set(self.chats.values())))["sessions"]
        rates = self.fixture["provider"]["rates"]
        tokens = 0
        usd = 0.0
        for session in self.cost.values():
            parts = session["usage"]
            stored = session["session_usage"]
            tokens += max(sum(int(stored.get(k, 0) or 0) for k in (
                "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"
            )), sum(p["input_tokens"] + p["output_tokens"] + p["cache_read_tokens"] + p["cache_write_tokens"]
                    for p in parts))
            usd += max(float(stored.get("cost_usd") or 0), sum(float(p["cost_usd"]) for p in parts))
        return {"tokens": tokens, "recorded_cost_usd": round(usd, 6) if rates else None,
                "portal_turn_logs": sum(len(s["usage"]) for s in self.cost.values()),
                "forwarded_messages": sum(row["forwarded"] for row in self.turns.values())}

    async def budget(self, *, new_message=False):
        if time.monotonic() >= self.end:
            raise Blocked("Wall clock limit reached")
        usage = await self.usage()
        cost = usage["recorded_cost_usd"]
        if (usage["tokens"] >= self.args.max_tokens or
                (cost is not None and cost >= self.args.max_cost_usd) or
                (new_message and usage["forwarded_messages"] >= self.args.max_messages)):
            raise Blocked(f"Admission budget reached: {usage}")
        return usage

    def sid(self, alias):
        if alias not in self.chats:
            raise Blocked(f"QA conversation {alias} has not been created")
        return self.chats[alias]

    def link(self, sid, **query):
        return f"{self.base}/chat?" + urlencode({"conversation": sid, **query})

    def locate(self, selector):
        return self.page.locator(selector)

    async def ready(self, *, send_timeout_ms=5000):
        await expect(self.locate("#assistantInput")).to_be_visible()
        await expect(self.locate("#assistantInput")).to_be_enabled()
        await expect(self.locate("#assistantSend")).to_have_text("Send", timeout=send_timeout_ms)

    async def navigate(self, path, page=None):
        require(path.startswith("/") and not path.startswith("//"), f"Invalid relative path: {path}")
        return await (page or self.page).goto(self.args.origin + path, wait_until="domcontentloaded")

    async def login(self, page, actor, path):
        await self.navigate("/dev-login/?" + urlencode(
            {"as": actor if actor == "superuser" else f"{actor}:{self.args.org}/{self.args.studio}",
             "next": path}), page)
        await page.wait_for_url(re.compile(re.escape(self.args.origin + path)), wait_until="domcontentloaded")

    async def use(self, actor):
        if actor in self.contexts:
            self.page = self.contexts[actor].pages[0]
            return
        stored = getattr(self.args, actor + "_state")
        context = await self.browser.new_context(
            storage_state=str(stored) if stored else None, viewport=WIDTH, service_workers="block",
            http_credentials=self.args.proxy_credentials,
        )
        self.contexts[actor] = context
        context.on("page", self.observe)
        if not self.args.loopback:
            await context.add_init_script(f"({OBSERVE_STREAM_ABORT})({json.dumps(STREAM_ABORTS)})")
        await context.route("**/*", self.route)
        self.page = await context.new_page()
        self.page.set_default_timeout(12000)
        chat_only = self.args.profile == "vertica"
        start = self.base + "/chat" if chat_only else self.published
        if self.args.dev_login:
            await self.login(self.page, actor, start)
        else:
            await self.navigate(start)
        await expect(self.locate("#assistantInput" if chat_only else "#fwOptionsWrap")).to_be_visible(timeout=20000)

    def observe(self, page):
        page.on("console", lambda msg: self.log("console", level=msg.type, text=msg.text[:2000]))
        page.on("pageerror", lambda exc: self.log("pageerror", error=str(exc)[:2000]))
        page.on("requestfailed", lambda req: self.log(
            "requestfailed", path=urlsplit(req.url).path, method=req.method,
            user_message=self.is_user_message(req), error=req.failure))
        page.on("requestfinished", lambda req: self.log("message_finished", path=urlsplit(req.url).path)
                if self.is_user_message(req) else None)
        page.on("response", lambda res: self.log(
            "http", path=urlsplit(res.url).path, method=res.request.method, status=res.status,
            user_message=self.is_user_message(res.request), request_id=res.headers.get("x-request-id"),
            content_type=res.headers.get("content-type")))
        page.on("requestfinished", self.observe_pending)
        page.on("dialog", self.dismiss)

    @staticmethod
    def is_user_message(request):
        return (request.method == "POST" and urlsplit(request.url).path.endswith("/message")
                and bool((request.post_data_json or {}).get("message")))

    async def observe_pending(self, request):
        if self.case not in {"L02", "L03"} or request.method != "POST":
            return
        path = urlsplit(request.url).path
        match = SESSION.search(path)
        case = self.case
        if not match or match[2] != "message" or self.turns.get(case, {}).get("sid") != match[1]:
            return
        response = await request.response()
        if not response or not response.ok or not response.headers.get("content-type", "").startswith("text/event-stream"):
            return
        try:
            frames = (await response.text()).splitlines()
            kind, endpoint = ("source_wait", "source-queries") if case == "L02" else ("private_run_wait", "private-runs")
            for line in frames:
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                identifier = event.get("id", "")
                if event.get("type") != kind or not re.fullmatch(r"[a-f0-9-]{36}", identifier):
                    continue
                status_path = f"{path.removesuffix('/message')}/{endpoint}/{identifier}"
                if event.get("status_url") != status_path:
                    continue
                # Check the real job as soon as the wait frame arrives, before the next UI poll.
                headers = {"X-Trellum-Chat-Purpose": "workspace"}
                actor = request.headers.get("x-trellum-chat-actor")
                if actor:
                    headers["X-Trellum-Chat-Actor"] = actor
                status = await request.frame.evaluate("""async ({path, headers}) => {
                    const response = await fetch(path, {headers, cache: 'no-store', signal: AbortSignal.timeout(3000)});
                    return response.ok ? response.json() : null;
                }""", {"path": status_path, "headers": headers})
                if (self.case == case and status and status.get("id") == identifier
                        and status.get("state") in {"accepted", "running"}):
                    self.log("pending_job", sid=match[1], id=identifier, state=status["state"], kind=kind)
        except (BrowserError, ValueError):
            # A departed document can cancel this extra read. No pending evidence was captured.
            return

    async def dismiss(self, dialog):
        self.dialogs.append(dialog.type)
        self.log("dialog", kind=dialog.type, message=dialog.message)
        await dialog.dismiss()

    def begin_create(self, alias, path):
        if alias in self.state["creates"]:
            raise Blocked(f"Creation for {alias} was already attempted. Inspect state.json before any new run.")
        self.creation = (alias, path)

    async def reconcile_creation(self, alias):
        async with self.creation_lock:
            if alias in self.chats:
                return self.chats[alias]
            row = self.state["creates"].get(alias)
            if not row:
                return None
            value = (await self.audit("creation", claim=row))["sid"]
            if value is None:
                return None
            sid = str(value)
            require(sid not in self.chats.values(), "QA conversation cannot be reused under a different alias")
            self.chats[alias] = sid
            self.persist()
            self.creation = None
            self.log("chat_created", alias=alias, sid=sid)
            return sid

    async def open_chat(self, alias, actor="developer", *, report=False, **query):
        await self.use(actor)
        if alias in self.state["creates"] and alias not in self.chats:
            if not await self.reconcile_creation(alias):
                raise Blocked(f"Conversation creation uncertain for {alias}; the original write will not be replayed")
        if alias in self.chats:
            await self.navigate(self.link(self.sid(alias), **query))
        elif report:
            await self.navigate(self.published)
            await self.locate("#fwOptionsBtn").click()
            self.begin_create(alias, self.base + "/api/assistant/reports/" + self.args.report + "/chat")
            await self.locate("#fwOptionsDropdown").get_by_text("Open in Chat", exact=True).click()
            await self.wait(lambda: self.reconcile_creation(alias), "fresh report conversation")
            await self.page.wait_for_url(re.compile(rf"[?&]conversation={self.sid(alias)}(?:&|$)"))
        else:
            if alias in self.state["creates"]:
                raise Blocked(f"Conversation creation uncertain for {alias}")
            await self.navigate(self.base + "/chat")
            await self.sidebar()
            await self.locate("#chatNew").click()
        sid = self.chats.get(alias)
        if any(turn["sid"] == sid and turn["forwarded"] and "after" not in turn for turn in self.turns.values()):
            await expect(self.locate("#assistantInput")).to_be_visible()
        else:
            await self.ready()

    async def sidebar(self):
        toggle = self.locate("[data-console-toggle]")
        if await toggle.is_visible() and await toggle.get_attribute("aria-expanded") == "false":
            await toggle.click()
        await expect(self.locate("#consoleSidebar")).to_be_visible()

    async def portal(self):
        await self.sidebar()
        await self.locate(f'.tl-console-areas a[href="{self.base}/"]').click()
        await self.page.wait_for_url(self.args.origin + self.base + "/")

    async def return_ui(self):
        await self.sidebar()
        await self.locate(f'.tl-console-areas a[href="{self.base}/chat"]').click()

    async def follow(self, alias):
        await self.sidebar()
        await self.locate(f'#chatHistoryList a[data-conversation="{self.sid(alias)}"]').click()

    async def wait(self, probe, label, timeout=15):
        until = min(self.end, time.monotonic() + timeout)
        while time.monotonic() < until:
            value = probe()
            if asyncio.iscoroutine(value):
                value = await value
            if value:
                return value
            await asyncio.sleep(.2)
        raise AssertionError(f"Timed out waiting for {label}")

    async def route(self, route):
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(self.args.origin + "/"):
            await route.abort()
            return
        match = SESSION.search(path)
        sid, detail = match.groups() if match else (None, None)
        if sid and sid not in self.chats.values():
            if self.creation and self.creation[0] in self.state["creates"]:
                # The browser can issue its first send before the response callback has parsed the new ID.
                try:
                    alias = self.creation[0]
                    await self.wait(lambda: self.reconcile_creation(alias), "new chat receipt", timeout=5)
                except AssertionError:
                    pass
            if sid not in self.chats.values():
                await route.abort()
                return
        if req.method not in ("GET", "HEAD"):
            if req.method != "POST" or not path.startswith(self.base + "/api/assistant/"):
                await self.deny(route, "unexpected write")
                return
            body = req.post_data_json or {}
            if self.creation and path == self.creation[1]:
                alias = self.creation[0]
                if alias in self.state["creates"]:
                    await self.deny(route, "repeated or uncertain conversation creation")
                    return
                headers = req.headers
                key, actor = headers.get("idempotency-key", ""), headers.get("x-trellum-chat-actor", "")
                if not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key) or not actor.isdecimal():
                    await self.deny(route, "chat creation missing actor or idempotency key")
                    return
                self.state["creates"][alias] = {"idempotency_key": key, "actor": actor,
                                                "report_context": "/reports/" in path}
                self.persist()
            elif sid and detail == "message":
                if not await self.admit_message(route, sid, body):
                    return
            elif not (sid and detail and PRIVATE_WRITE.fullmatch(detail)):
                await self.deny(route, "write is outside private QA actions")
                return
        try:
            if self.args.loopback:
                await self.relay(route)
            else:
                await route.continue_()
        except BrowserError:
            # Browser-side cancellation can race Playwright's interception on navigation.
            self.log("request_cancelled_during_interception", path=path, method=req.method)

    async def deny(self, route, reason):
        self.log("blocked_request", path=urlsplit(route.request.url).path, reason=reason)
        await route.abort()

    async def admit_message(self, route, sid, body):
        action = self.action
        if body.get("cancel_turn"):
            if action and action.get("stop") and self.chats.get(action["alias"]) == sid:
                action["stop"] = False
                self.turns[action["key"]]["stop_forwarded"] = True
                self.persist()
                self.log("stop_forwarded", sid=sid)
                return True
            await self.deny(route, "unexpected Stop")
            return False
        resume = body.get("resume_private_run") or body.get("resume_source_query")
        if resume:
            if not any(t["sid"] == sid and t["forwarded"] for t in self.turns.values()):
                await self.deny(route, "continuation without a guarded QA turn")
                return False
            try:
                # The product owns continuation idempotency. Observe both tabs' requests.
                await self.budget()
            except Blocked as exc:
                await self.deny(route, str(exc))
                return False
            self.log("continuation", sid=sid, id=resume)
            return True
        prompt = body.get("message", "")
        if (not action or self.chats.get(action["alias"]) != sid or
                not action["match"](prompt) or action["key"] in self.turns):
            await self.deny(route, "repeated or unexpected message")
            return False
        key = action["key"]
        self.turns[key] = {"sid": sid, "prompt": prompt, "forwarded": not action["drop"],
                           "before": action["before"], "body": body,
                           "idempotency_key": route.request.headers.get("idempotency-key")}
        self.persist()
        self.log("message_forwarded" if not action["drop"] else "message_dropped_before_transport",
                 sid=sid, key=key)
        if action["drop"]:
            await route.abort("internetdisconnected")
            return False
        return True

    async def relay(self, route):
        headers = await route.request.all_headers()
        try:
            status, headers, body = await asyncio.to_thread(self.loopback_fetch, route.request.method,
                                                          route.request.url, headers,
                                                          route.request.post_data_buffer)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            self.log("loopback_error", error=str(exc))
            await route.abort()
            return
        if route.request.is_navigation_request() and status in (301, 302, 303, 307, 308):
            location = urljoin(route.request.url, headers["location"])
            require(location.startswith(self.args.origin + "/"), "Cross-origin loopback redirect")
            # Chromium only intercepts the first hop of a redirect. Keep the next navigation routed.
            literal = json.dumps(location).replace("<", "\\u003c")
            await route.fulfill(status=200, headers={**headers, "content-type": "text/html"},
                                body=f"<script>location.replace({literal})</script>")
        else:
            await route.fulfill(status=status, headers=headers, body=body)

    def loopback_fetch(self, method, url, headers, body):
        parsed = urlsplit(url)
        upstream = urlsplit(self.args.loopback)
        conn = http.client.HTTPConnection(upstream.hostname, upstream.port, timeout=280)
        outgoing = {k: v for k, v in headers.items() if k not in (
            "host", "accept-encoding", "connection", "content-length", "authorization"
        )}
        outgoing.update({"Host": parsed.netloc, "X-Forwarded-Proto": parsed.scheme})
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        try:
            conn.request(method, path, body=body, headers=outgoing)
            res = conn.getresponse()
            result = {}
            for name, value in res.getheaders():
                key = name.lower()
                if key == "set-cookie" and key in result:
                    result[key] += "\n" + value
                elif key not in {"content-length", "transfer-encoding", "connection"}:
                    result[key] = value
            return res.status, result, res.read()
        finally:
            conn.close()

    async def start(self, key, alias, prompt=None, *, click=None, match=None, stop=False, drop=False):
        if key in self.turns:
            turn = self.turns[key]
            require(turn["sid"] == self.sid(alias), "Conversation mismatch on resume")
            self.log("resume_without_send", key=key, sid=turn["sid"])
            return turn
        await self.budget(new_message=not drop)
        sid = self.chats.get(alias)
        if sid:
            before = await self.inspect(sid)
            if before["busy"] or before["pending"]:
                raise Blocked(f"Previous turn still active in QA conversation {sid}")
            # Never enqueue another paid write after a previously unknown outcome.
            for old in self.turns.values():
                if old["sid"] == sid and old["forwarded"]:
                    expected = max(t["before"]["users"].count(old["prompt"]) + 1 for t in self.turns.values()
                                   if t["sid"] == sid and t["forwarded"] and t["prompt"] == old["prompt"])
                    if before["users"].count(old["prompt"]) != expected:
                        raise Blocked(f"Previous write has no reconciled durable transcript entry in {sid}")
        else:
            before = {"users": [], "usage": [], "source": [], "runs": [], "revisions": [], "previews": []}
            self.begin_create(alias, self.base + "/api/assistant/sessions")
        self.action = {"key": key, "alias": alias, "match": match or (lambda value: value == prompt),
                       "before": before, "stop": stop, "drop": drop}
        if prompt is not None:
            await self.locate("#assistantInput").fill(prompt)
        await (click() if click else self.locate("#assistantSend").click())
        return await self.wait(lambda: self.turns.get(key), f"browser submission {key}")

    def stopped_before_usage(self, turn, legs, snapshot):
        if len(legs) != 1 or not turn.get("activity"):
            return False
        row = legs[0]
        if (row["trigger"] != "message" or row["error_code"] != "turn_cancelled" or not row["request_id"]
                or row["provider"] != "openai" or row["model"] != self.args.model or row["tool_names"]
                or any(row[name] for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"))
                or any(snapshot[name] != turn["before"][name] for name in ("source", "runs", "revisions"))):
            return False
        if turn.get("stop_forwarded"):
            return True
        # Older runs recorded the Stop guard in browser evidence only.
        return any(event["event"] == "stop_forwarded" and event.get("sid") == turn["sid"]
                   for evidence in (self.root / self.case).glob("*/browser.json")
                   for event in read(evidence, []))

    async def completed(self, key, *, stopped=False):
        turn = self.turns[key]
        sid = turn["sid"]
        if turn.get("after"):
            return turn["after"]
        while time.monotonic() < self.end:
            snap = await self.inspect(sid)
            legs = snap["usage"][len(turn["before"]["usage"]):]
            count = snap["users"].count(turn["prompt"])
            expected = turn["before"]["users"].count(turn["prompt"]) + 1
            require(count <= expected, f"Duplicate durable submission for {key}")
            if (count == expected and legs and not snap["busy"] and not snap["pending"]
                    and legs[-1]["outcome"] != "paused"):
                metered = any(row["provider"] == self.fixture["provider"]["provider"] and row["model"] == self.args.model
                              and row["request_id"] and (row["input_tokens"] + row["cache_read_tokens"] + row["output_tokens"]) > 0
                              for row in legs)
                if self.args.profile == "vertica":
                    expected_runtime = self.args.switch_to if self.args.switch_to and key == "V02" else self.args.workspace_runtime
                    require(all(row["runtime"] == expected_runtime and row["model"] == self.args.model
                                and row["provider"] == self.fixture["provider"]["provider"] for row in legs),
                            "A message or source continuation used a different runtime or model")
                if stopped:
                    require(legs[-1]["outcome"] == "cancelled" and legs[-1]["error_code"] == "turn_cancelled",
                            "Stop did not cancel the original turn")
                    require(metered or self.stopped_before_usage(turn, legs, snap),
                            "No metered turn or evidenced early Stop")
                else:
                    require(metered, "No metered request to the configured model for this turn")
                    require(legs[-1]["outcome"] == "succeeded", f"Unexpected real turn outcome: {legs[-1]}")
                turn["after"] = snap
                self.persist()
                return snap
            if time.monotonic() > turn.get("wait_until", float("inf")):
                break
            await asyncio.sleep(.8)
        raise Blocked(f"Turn {key} has no reconciled terminal outcome. Resume with the same artifact directory.")

    async def finish(self, key, **options):
        self.turns[key]["wait_until"] = time.monotonic() + self.args.turn_seconds
        snap = await self.completed(key, **options)
        self.answer_prompt = self.turns[key]["prompt"]
        self.answer_occurrence = self.turns[key]["before"]["users"].count(self.answer_prompt) + 1
        if not await self.locate("#assistantInput").is_visible() and await self.locate("#privateReportChat").is_visible():
            await self.locate("#privateReportChat").click()
        # A terminal DB row can precede the next five-second browser status
        # poll and its transcript fetch. Wait for the original tab to finish.
        turn = self.turns[key]
        legs = snap["usage"][len(turn["before"]["usage"]):]
        worker = any(row["trigger"] == "source_resume" for row in legs)
        remaining = min(turn["wait_until"], self.end) - time.monotonic()
        require(remaining > 0, "Turn exceeded its time limit before the chat became ready")
        start = time.monotonic()
        await self.ready(send_timeout_ms=max(1, int(1000 * min(12 if worker else 5, remaining))))
        self.log("chat_ready", key=key, after_worker=worker, wait_ms=round(1000 * (time.monotonic() - start)))
        bodies = self.locate("#assistantMessages .assistant-msg.user .assistant-message-body")
        exact = re.compile(r"^\s*" + r"\s+".join(map(re.escape, self.answer_prompt.split())) + r"\s*$")
        await expect(bodies.filter(has_text=exact).nth(self.answer_occurrence - 1)).to_be_visible()
        return snap

    async def answer_locator(self):
        messages = self.locate("#assistantMessages .assistant-msg")
        if not self.answer_prompt:
            return self.locate("#assistantMessages .assistant-msg.assistant").last
        prompt = " ".join(self.answer_prompt.split())
        index = await messages.evaluate_all(r"""(nodes, {prompt, occurrence}) => {
            let active = false, answer = -1, matched = 0;
            for (const [i, node] of nodes.entries()) {
                if (node.classList.contains('user')) {
                    if (active) break;
                    const same = node.querySelector('.assistant-message-body')?.textContent.replace(/\s+/g, ' ').trim() === prompt;
                    if (same) matched++;
                    active = same && matched === occurrence;
                } else if (active && node.classList.contains('assistant') && node.innerText.trim()) {
                    answer = i;
                }
            }
            return answer;
        }""", {"prompt": prompt, "occurrence": self.answer_occurrence})
        return messages.nth(index) if index >= 0 else None

    async def answer(self):
        answer = await self.wait(self.answer_locator, "assistant answer for the submitted prompt")
        await expect(answer).to_be_visible()
        return await answer.inner_text()
