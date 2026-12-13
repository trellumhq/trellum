"""Fingerprint the portal and executor code used by the Vertica chat profile."""
import hashlib


def product_fingerprint(root):
    digest = hashlib.sha256()
    paths = [path for directory in ("apps/assistant", "trellum/data")
             for path in (root / directory).glob("*.py")]
    paths.extend(root / path for path in (
        "apps/orgs/workspace_runtime.py", "apps/orgs/views.py", "apps/orgs/forms.py", "apps/orgs/models.py",
        "apps/runner/management/commands/runworker.py",
        "static/assistant-settings.js", "static/assistant.js", "static/assistant-private-reports.js",
        "static/assistant-workspace.css", "apps/assistant/opencode_catalog.json",
        "templates/orgs/assistant.html", "templates/assistant/workspace.html",
        "runtime/opencode/workspace.mjs", "runtime/opencode/package.json", "runtime/opencode/package-lock.json",
    ))
    for path in sorted(paths):
        digest.update(str(path.relative_to(root)).encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
