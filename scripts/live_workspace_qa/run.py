#!/usr/bin/env python3
"""Opt-in paid browser acceptance for an existing Trellum QA studio."""
import argparse
import asyncio
import fcntl
import json
import math
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent


def plan():
    rows = [line.split("\t") for line in (HERE / "scenarios.tsv").read_text().splitlines() if line]
    if len(rows) != len({row[0] for row in rows}) or any(len(row) != 3 for row in rows):
        raise ValueError("Invalid scenario catalog")
    return {name: {"action": action, "expected": expected} for name, action, expected in rows}


def options():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="Print scenario catalog without browser or model access")
    mode.add_argument("--collect", action="store_true", help="Validate executable scenario coverage and dependencies")
    mode.add_argument("--preflight", action="store_true", help="Check login, fixture and provider configuration, no sends")
    mode.add_argument("--live", action="store_true", help="Explicit consent to use the configured paid real model")
    p.add_argument("--origin", default=os.environ.get("LIVE_QA_ORIGIN"))
    p.add_argument("--loopback", default=os.environ.get("LIVE_QA_LOOPBACK"))
    p.add_argument("--audit-container", default=os.environ.get("LIVE_QA_AUDIT_CONTAINER"))
    p.add_argument("--org", default=os.environ.get("LIVE_QA_ORG", "demo"))
    p.add_argument("--studio", default=os.environ.get("LIVE_QA_STUDIO", "demo"))
    p.add_argument("--report", default=os.environ.get("LIVE_QA_REPORT", "store-health"))
    p.add_argument("--report-rows", type=int, default=8678)
    p.add_argument("--target-source", default=os.environ.get("LIVE_QA_TARGET_SOURCE", "sample_channel_targets"))
    p.add_argument("--sales-source", default=os.environ.get("LIVE_QA_SALES_SOURCE", "sample_sales"))
    p.add_argument("--model", default=os.environ.get("LIVE_QA_MODEL", "gpt-6.2-sol"))
    p.add_argument("--tls-spki", default=os.environ.get("LIVE_QA_TLS_SPKI"))
    p.add_argument("--chrome", default=os.environ.get("LIVE_QA_CHROME"))
    p.add_argument("--artifacts", type=Path)
    p.add_argument("--dev-login", action="store_true")
    for actor in ("superuser", "developer", "viewer"):
        p.add_argument(f"--{actor}-state", type=Path, default=os.environ.get(f"LIVE_QA_{actor.upper()}_STATE"))
    p.add_argument("--cases", help="Comma-separated IDs. Other cases retain recorded outcome.")
    p.add_argument("--with-deps", action="store_true", help="Include prerequisites when running a subset")
    p.add_argument("--recheck", action="store_true", help="Re-execute selected browser checks, preserving all send guards")
    p.add_argument("--repair-snapshot-copy", action="store_true",
                   help="Ask Chat once to repair the existing failed F08 copy in place; preserve its original attempt")
    p.add_argument("--max-cost-usd", type=float)
    p.add_argument("--max-tokens", type=int)
    p.add_argument("--max-messages", type=int, default=30)
    p.add_argument("--max-seconds", type=int, default=3600)
    p.add_argument("--turn-seconds", type=int, default=480)
    p.add_argument("--allow-unknown-pricing", action="store_true",
                   help="Allow limited live execution when price is unknown; enforce token/time/send thresholds")
    args = p.parse_args()
    if args.plan or args.collect:
        return args
    if not args.origin or not args.artifacts:
        p.error("--origin and --artifacts are required")
    parsed = urlsplit(args.origin)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or (
            parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        p.error("--origin must be an HTTP(S) origin with no credentials or path")
    args.origin = args.origin.rstrip("/")
    proxy_user = os.environ.get("LIVE_QA_PROXY_USER")
    proxy_password = os.environ.get("LIVE_QA_PROXY_PASSWORD")
    password_file = os.environ.get("LIVE_QA_PROXY_PASSWORD_FILE")
    if password_file:
        if proxy_password:
            p.error("Supply either the proxy password file or password environment variable")
        proxy_password = Path(password_file).read_text().rstrip("\r\n")
    if bool(proxy_user) != bool(proxy_password) or (proxy_user and parsed.scheme != "https"):
        p.error("Proxy Basic credentials require both environment fields and an HTTPS origin")
    args.proxy_credentials = (
        {"origin": args.origin, "username": proxy_user, "password": proxy_password}
        if proxy_user else None
    )
    if args.loopback:
        endpoint = urlsplit(args.loopback)
        if (endpoint.scheme != "http" or endpoint.hostname not in ("127.0.0.1", "::1") or
                endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment or endpoint.username):
            p.error("--loopback accepts only a local HTTP transport origin")
    args.artifacts = args.artifacts.expanduser().resolve()
    if args.artifacts.is_relative_to(HERE.parent.parent):
        p.error("Evidence and state must be outside the repository")
    if not args.dev_login and not (args.superuser_state and args.developer_state and args.viewer_state):
        p.error("Supply all three authenticated storage states, or use explicit --dev-login on a QA instance")
    if args.dev_login and any(getattr(args, f"{actor}_state") for actor in ("superuser", "developer", "viewer")):
        p.error("Choose either dev login or the stored session states")
    args.proxy_log = None
    commands = ["LIVE_QA_DJANGO", "LIVE_QA_PSQL"]
    if "LIVE_QA_PROXY_LOG" in os.environ:
        commands.append("LIVE_QA_PROXY_LOG")
    for name in commands:
        try:
            cmd = json.loads(os.environ[name])
            if not isinstance(cmd, list) or not cmd or not all(isinstance(part, str) for part in cmd):
                raise ValueError
        except (ValueError, KeyError):
            p.error(f"{name} must be a JSON command argument array")
        if name == "LIVE_QA_PROXY_LOG":
            args.proxy_log = cmd
    if args.live and not (args.max_cost_usd and math.isfinite(args.max_cost_usd) and args.max_cost_usd > 0
                          and args.max_tokens and args.max_tokens > 0):
        p.error("Live execution requires positive --max-cost-usd and --max-tokens")
    if min(args.max_messages, args.max_seconds, args.turn_seconds, args.report_rows) < 1:
        p.error("Message, time, and fixture row limits must be positive")
    return args


def ordering(catalog, cases, chosen, with_deps):
    if set(catalog) != set(cases):
        raise ValueError(f"Scenario coverage mismatch: {set(catalog) ^ set(cases)}")
    if chosen - catalog.keys():
        raise ValueError(f"Unknown scenario IDs: {chosen - catalog.keys()}")
    ordered = []
    visited = set()

    def visit(name, stack):
        if name in stack:
            raise ValueError(f"Dependency cycle at {name}")
        if name in visited:
            return
        for other in cases[name][1]:
            if other not in cases:
                raise ValueError(f"{name}: unknown dependency {other}")
            if other in chosen or with_deps:
                visit(other, stack | {name})
        visited.add(name)
        ordered.append(name)

    for name in catalog:
        if name in chosen:
            visit(name, set())
    return ordered


async def run(args, catalog, cases, selected):
    from playwright.async_api import async_playwright
    from browser import Blocked, Browser, read, require, save
    from checks import reference

    root = args.artifacts
    results_file = root / "results.json"
    previous = read(results_file, {})
    results = previous.get("cases", {})
    started = time.monotonic()
    report = {"intended": selected, "model": args.model, "cases": results, "status": "setup_error",
              "transport": "buffered_loopback" if args.loopback else "streaming_browser"}
    save(results_file, report)
    try:
        async with async_playwright() as pw:
            launch_args = [f"--ignore-certificate-errors-spki-list={args.tls_spki}"] if args.tls_spki else []
            browser = await pw.chromium.launch(executable_path=args.chrome, headless=True, args=launch_args)
            h = Browser(args, browser)
            try:
                h.fixture = await h.audit("fixture")
                provider = h.fixture["provider"]
                require(provider["enabled"] and provider["actions"] and provider["provider"] == "openai"
                        and provider["api"] == "responses" and provider["model"] == args.model,
                        f"Expected enabled OpenAI Responses with model {args.model}: {provider}")
                if args.live and not provider["rates"] and not args.allow_unknown_pricing:
                    raise Blocked("Provider pricing unknown. Configure it or explicitly allow unknown pricing.")
                identity = {k: getattr(args, k) for k in ("origin", "org", "studio", "report", "model")}
                require(h.state.get("identity", identity) == identity, "Evidence belongs to another target or model")
                published = h.fixture["published"]
                require(h.state.get("published", published) == published, "Published fixture changed since this run")
                h.state.update(identity=identity, published=published)
                h.persist()
                await reference(h)
                report["provider"] = provider
                print(f"Configured model {provider['model']} (OpenAI Responses), rates {provider['rates']}", flush=True)
                for role in ("superuser", "viewer", "developer"):
                    await h.use(role)
                if args.preflight:
                    report["status"] = "setup_verified"
                    return 0
                report["status"] = "running"
                for name in selected:
                    old = results.get(name, {})
                    if old.get("status") == "passed" and not args.recheck:
                        continue
                    func, deps = cases[name]
                    h.case = name
                    h.answer_prompt = None
                    attempt = old.get("attempt", 0) + 1
                    h.case_dir = root / name / str(attempt)
                    h.case_dir.mkdir(parents=True, exist_ok=True)
                    item = dict(catalog[name], attempt=attempt, status="started", evidence=str(h.case_dir.relative_to(root)))
                    results[name] = item
                    save(results_file, report)
                    missing = [dep for dep in deps if results.get(dep, {}).get("status") != "passed"]
                    traced = []
                    try:
                        if missing:
                            raise Blocked(f"Prerequisites did not pass: {', '.join(missing)}")
                        for role, context in h.contexts.items():
                            await context.tracing.start(screenshots=True, snapshots=True, sources=True)
                            traced.append((role, context))
                        timeout = h.end - time.monotonic()
                        if timeout <= 0:
                            raise Blocked("Wall clock limit reached")
                        async with asyncio.timeout(timeout):
                            await func(h)
                            require(h.page or (h.case_dir / "switched-account.png").is_file(),
                                    "No UI evidence from the scenario")
                        if h.page:
                            await h.page.screenshot(path=h.case_dir / "view.png", timeout=8000)
                        item["status"] = "passed"
                    except Blocked as exc:
                        item.update(status="blocked", reason=str(exc))
                    except Exception as exc:
                        item.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
                    finally:
                        if h.page and item["status"] != "passed":
                            try:
                                await h.page.screenshot(path=h.case_dir / "view.png", timeout=5000)
                            except Exception as exc:
                                h.log("screenshot_error", error=str(exc))
                        for role, context in traced:
                            if h.contexts.get(role) is context:
                                await context.tracing.stop(path=h.case_dir / f"{role}.zip")
                        h.action = None
                        h.creation = None
                        current = [event for event in h.events if event["case"] == name]
                        if current:
                            save(h.case_dir / "browser.json", current)
                            h.events = [event for event in h.events if event["case"] != name]
                        print(name, item["status"], item.get("reason", ""), flush=True)
                        save(results_file, report)
                report["usage"] = await h.usage()
                unchanged = (await h.audit("published"))["published"] == h.state["published"]
                report["published_unchanged"] = unchanged
                observed_cost = report["usage"]["recorded_cost_usd"]
                within_budget = report["usage"]["tokens"] <= args.max_tokens and (
                    observed_cost is None or observed_cost <= args.max_cost_usd)
                report["within_recorded_budget"] = within_budget
                report["status"] = "passed" if unchanged and within_budget and all(
                    results.get(name, {}).get("status") == "passed" for name in selected) else "incomplete"
                report["full_suite_passed"] = unchanged and within_budget and all(
                    results.get(name, {}).get("status") == "passed" for name in catalog)
                return 0 if report["status"] == "passed" else 1
            finally:
                await browser.close()
    except Exception as exc:
        report["status"] = "interrupted" if report["status"] == "running" else "setup_error"
        report["reason"] = f"{type(exc).__name__}: {exc}"
        print(report["reason"], file=sys.stderr)
        return 2
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        save(results_file, report)


def main():
    args = options()
    catalog = plan()
    if args.plan:
        for name, row in catalog.items():
            print(name, row["action"], row["expected"], sep="\t")
        return 0
    import report_cases  # registers executable report journeys
    from chat_cases import CASES

    chosen = set(args.cases.split(",")) if args.cases else set(catalog)
    selected = ordering(catalog, CASES, chosen, args.with_deps)
    if args.collect:
        for name in selected:
            func, deps = CASES[name]
            print(f"{name}\t{func.__module__}.{func.__name__}\t{','.join(deps)}")
        print(f"{len(selected)} executable browser scenarios")
        return 0
    os.umask(0o077)
    args.artifacts.mkdir(parents=True, exist_ok=True)
    if args.artifacts.stat().st_mode & 0o077:
        raise SystemExit("Artifact directory must be private. Use a new directory or chmod 700.")
    with (args.artifacts / "runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return asyncio.run(run(args, catalog, CASES, selected))


if __name__ == "__main__":
    sys.exit(main())
