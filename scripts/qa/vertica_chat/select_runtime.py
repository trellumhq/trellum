"""Use the real administrator selector in a dedicated local Vertica QA demo."""
import argparse
import os
import subprocess
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", choices=("trellum", "opencode"))
    args = parser.parse_args()
    project = os.environ.get("TRELLUM_VERTICA_CHAT_PROJECT", "trellum-vertica-catalog-qa")
    if project not in {"trellum-vertica-opencode-qa", "trellum-vertica-catalog-qa"}:
        parser.error("Use a dedicated local Vertica project.")
    binding = subprocess.check_output(["docker", "port", f"{project}-web-1", "8050/tcp"],
                                      timeout=10, text=True).strip()
    host, _, port = binding.rpartition(":")
    if host != "127.0.0.1" or not port.isdecimal():
        parser.error("Expected one loopback demo binding.")
    path = "/orgs/demo/settings/assistant"
    origin = "http://" + binding
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("LIVE_QA_CHROME"))
        page = browser.new_page()
        page.goto(origin + "/dev-login/?" + urlencode({"as": "superuser", "next": path}))
        expect(page).to_have_url(origin + path)
        form = page.locator("#workspaceRuntimeForm")
        choice = form.locator("select")
        expect(choice).to_be_enabled()
        if form.get_attribute("data-pending") != "true" or choice.input_value() != args.runtime:
            with page.expect_response(lambda r: r.request.method == "POST" and r.url == origin + path) as submitted:
                choice.select_option(args.runtime)
            if not submitted.value.ok:
                raise SystemExit(f"The administrator selector returned HTTP {submitted.value.status}.")
        # Reload to establish that the selector actually committed in the database.
        page.reload()
        expect(form).to_have_attribute("data-pending", "false", timeout=100_000)
        if form.get_attribute("data-active") != args.runtime:
            message = form.locator("[role=status]").inner_text()
            raise SystemExit("The runtime did not activate. " + message)
        expect(choice).to_have_value(args.runtime)
        print(form.locator("#workspaceRuntimeActive").inner_text())


if __name__ == "__main__":
    main()
