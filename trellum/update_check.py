"""Once a day, quietly: does local trellum match the connected portal (or latest release)?

When a project configures a ``trellum`` server in ``.mcp.json`` or
``.cursor/mcp.json``, the CLI overview, the end of a build, ``review start`` and
``trellum doctor`` ask that portal's public ``/api/version`` endpoint at most
once a day and report any version mismatch (older or newer) with the exact
``pip install trellum==<version>`` command. Standalone projects with no portal
ask the public releases feed at most once a day and report when a newer release
exists. Every failure -- no network, blocked egress, an empty or malformed
response, an unwritable home directory -- is silence, so an offline machine
sees exactly the output it sees today.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from trellum import __version__

FEED_URL = "https://api.github.com/repos/trellumhq/trellum/releases?per_page=10"
UPGRADE = "pip install -U trellum"
TIMEOUT = 1.5
_OFF = {"0", "false", "no", "off"}
_MCP_FILES = (".mcp.json", ".cursor/mcp.json")
_PORTAL_MCP_RE = re.compile(
    r"^(https?://[^/\s?#]+(?:/[^?\s#]*?)?)/s/[^/\s?#]+/[^/\s?#]+/mcp/?$"
)


def _project_root(root: str | os.PathLike[str] | None = None) -> Path:
    if root is not None:
        return Path(root)
    from trellum.project import get_project_root

    return Path(get_project_root())


def portal_base_url(root: str | os.PathLike[str] | None = None) -> str | None:
    """The connected portal base URL from ``.mcp.json`` or ``.cursor/mcp.json``, if any."""
    try:
        base = _project_root(root)
    except Exception:
        return None
    for rel in _MCP_FILES:
        try:
            conf = json.loads((base / rel).read_text(encoding="utf-8"))
            url = str(conf["mcpServers"]["trellum"]["url"]).strip()
        except Exception:
            continue
        match = _PORTAL_MCP_RE.fullmatch(url)
        if match:
            return match.group(1).rstrip("/")
    return None


def portal_sync_command(version: str) -> str:
    return f"pip install trellum=={version}"


def fetch_portal_version(base_url: str, timeout: float = TIMEOUT) -> str | None:
    """The portal's version from ``<portal>/api/version``, or None on any failure."""
    try:
        import urllib.request

        req = urllib.request.Request(f"{base_url.rstrip('/')}/api/version", headers={
            "User-Agent": f"trellum/{__version__}",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(65536).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        raw = data.get("version")
        if not raw and isinstance(data.get("framework"), dict):
            raw = data["framework"].get("tag")
        version = str(raw or "").strip().lstrip("v")
        return version if parse_version(version) else None
    except Exception:
        return None


def fetch_releases(url: str, timeout: float = TIMEOUT) -> list[dict] | None:
    """The feed's stable releases, newest first, or None on any failure at all.

    Drafts, prereleases and tags that are not plain versions are dropped, so
    the first entry is the newest release worth naming.
    """
    try:
        import urllib.request

        req = urllib.request.Request(url, headers={
            "User-Agent": f"trellum/{__version__}",
            "Accept": "application/vnd.github+json",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        releases = [
            {
                "tag": str(r["tag_name"]),
                "name": str(r.get("name") or r["tag_name"]),
                "notes": str(r.get("body") or ""),
                "url": str(r.get("html_url") or ""),
                "published_at": str(r.get("published_at") or ""),
            }
            for r in data
            if isinstance(r, dict) and parse_version(r.get("tag_name", ""))
            and not r.get("draft") and not r.get("prerelease")
        ]
        return sorted(releases, key=lambda r: parse_version(r["tag"]), reverse=True)
    except Exception:
        # A probe, like runner/ports.py: silence is the contract.
        return None


def parse_version(tag: str) -> tuple[int, ...] | None:
    # ponytail: no pre-release ordering; if tags ever carry rc suffixes,
    # switch to packaging.version.
    try:
        return tuple(int(p) for p in str(tag).strip().lstrip("v").split("."))
    except ValueError:
        return None


def is_newer(tag: str, than: str = __version__) -> bool:
    theirs, ours = parse_version(tag), parse_version(than)
    return bool(theirs and ours and theirs > ours)


def _portal_mismatch(version: str | None, ours: str = __version__) -> bool:
    theirs, mine = parse_version(version or ""), parse_version(ours)
    return bool(theirs and mine and theirs != mine)


def enabled(root: str | os.PathLike[str] | None = None) -> bool:
    """False under CI, ``FW_UPDATE_CHECK=0`` or ``update_check: false``.

    Reads config.yaml itself: ``project.load_project_config()`` warns aloud
    about a file it cannot parse, and this check adds no lines of its own.
    """
    if os.environ.get("FW_UPDATE_CHECK", "").lower() in _OFF or os.environ.get("CI"):
        return False
    try:
        import yaml

        with open(_project_root(root) / "config.yaml", encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except Exception:
        return True
    return not isinstance(config, dict) or str(config.get("update_check", True)).lower() not in _OFF


# ── the once-a-day stamp ──────────────────────────────────────────────────
# Best-effort, like review/state.py's sidecar: a home directory that cannot be
# written just means the check runs again next time. Path.home() itself
# raises for a uid with no passwd entry and no HOME, so it stays inside the
# guards too.

def _stamp_path() -> Path:
    return Path.home() / ".trellum" / "update-check.json"


def _today() -> str:
    """The machine's own calendar day: "once a day" means the user's day."""
    return datetime.now(timezone.utc).astimezone().date().isoformat()


def _read_stamp_file() -> dict:
    try:
        stamp = json.loads(_stamp_path().read_text(encoding="utf-8"))
        return stamp if isinstance(stamp, dict) else {}
    except Exception:
        return {}


def _todays_portals(stamp: dict, today: str) -> dict[str, dict]:
    raw = stamp.get("portals")
    if not isinstance(raw, dict):
        return {}
    return {
        url: entry
        for url, entry in raw.items()
        if isinstance(url, str) and isinstance(entry, dict) and entry.get("checked") == today
    }


def _todays_stamp() -> dict | None:
    today = _today()
    stamp = _read_stamp_file()
    return stamp if stamp.get("checked") == today else None


def _todays_portal_stamp(portal: str) -> dict | None:
    today = _today()
    return _todays_portals(_read_stamp_file(), today).get(portal)


def _save_stamp(payload: dict) -> None:
    try:
        path = _stamp_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    except Exception:
        pass


def _write_stamp(latest: dict | None) -> None:
    """Record today's answer -- a failed one too, so an offline machine asks
    once a day rather than once a build."""
    today = _today()
    portals = _todays_portals(_read_stamp_file(), today)
    payload: dict = {"checked": today, "latest": None, "url": ""}
    if latest:
        payload.update(latest=latest["tag"].lstrip("v"), url=latest["url"])
    if portals:
        payload["portals"] = portals
    _save_stamp(payload)


def _write_portal_stamp(portal: str, version: str | None) -> None:
    """Record today's portal answer -- including None when unreachable."""
    today = _today()
    existing = _read_stamp_file()
    portals = _todays_portals(existing, today)
    portals[portal] = {"checked": today, "version": version}
    payload: dict = {}
    if existing.get("checked") == today:
        payload.update(
            checked=today,
            latest=existing.get("latest"),
            url=str(existing.get("url") or ""),
        )
    payload["portals"] = portals
    _save_stamp(payload)


# ── the build end ─────────────────────────────────────────────────────────

def _print_portal_hint(version: str) -> None:
    print(f"\nHint: connected portal runs trellum {version} "
          f"(this is {__version__}).\n"
          f"      Sync: {portal_sync_command(version)}", flush=True)


def start(root: str | os.PathLike[str] | None = None) -> tuple[threading.Thread, list] | None:
    """Begin the check in the background; None when there is nothing to probe.
    The handle is the thread and the one-slot list its answer lands in."""
    if not enabled(root):
        return None
    portal = portal_base_url(root)
    if portal:
        if _todays_portal_stamp(portal) is not None:
            return None
        found: list = [None]

        def probe():
            version = fetch_portal_version(portal)
            found[0] = ("portal", version)
            _write_portal_stamp(portal, version)
    else:
        if _todays_stamp():
            return None
        found = [None]

        def probe():
            releases = fetch_releases(FEED_URL)
            latest = releases[0] if releases else None
            found[0] = ("feed", latest)
            _write_stamp(latest)

    thread = threading.Thread(target=probe, name="trellum-update-check", daemon=True)
    thread.start()
    return thread, found


def finish(
    handle: tuple[threading.Thread, list] | None,
    root: str | os.PathLike[str] | None = None,
) -> None:
    """Print the hint if the probe came back with an actionable version.

    Standalone release-feed probes never wait at build end. Connected-portal
    probes wait up to ``TIMEOUT`` once a day so fast ``review start`` or cached
    builds do not drop the studio's version check before it finishes.
    """
    portal = portal_base_url(root)
    if handle is None:
        if not enabled(root) or not portal:
            return
        version = str((_todays_portal_stamp(portal) or {}).get("version") or "")
        if _portal_mismatch(version):
            _print_portal_hint(version)
        return
    if handle[0].is_alive():
        if not portal:
            return
        handle[0].join(TIMEOUT)
        if handle[0].is_alive():
            return
    result = handle[1][0]
    if not result:
        return
    kind, value = result
    if kind == "portal":
        if _portal_mismatch(value):
            _print_portal_hint(value)
    elif value and is_newer(value["tag"]):
        print(f"\nHint: trellum {value['tag'].lstrip('v')} is available "
              f"(this is {__version__}).\n"
              f"      Upgrade: {UPGRADE}    Notes: {value['url']}", flush=True)


# ── doctor ────────────────────────────────────────────────────────────────

def doctor_detail(root: str | os.PathLike[str] | None = None) -> str:
    """The suffix for doctor's version row; "" whenever there is nothing to say."""
    if not enabled(root):
        return ""
    portal = portal_base_url(root)
    handle = start(root)                     # None: already asked today
    if handle:
        thread, found = handle
        # ponytail: the socket timeout does not bound name lookups, so this
        # join is what caps doctor's wait; a probe still running is dropped.
        thread.join(TIMEOUT)
        if thread.is_alive():
            return ""
        result = found[0]
        if portal:
            version = str(result[1] or "") if result else ""
        else:
            version = result[1]["tag"].lstrip("v") if result and result[1] else ""
    elif portal:
        version = str((_todays_portal_stamp(portal) or {}).get("version") or "")
    else:
        version = str((_todays_stamp() or {}).get("latest") or "")

    if portal:
        if _portal_mismatch(version):
            return f" -- portal runs {version} ({portal_sync_command(version)})"
        if parse_version(version) == parse_version(__version__):
            return " (matches portal)"
        return ""
    if is_newer(version):
        return f" -- {version} is available ({UPGRADE})"
    if parse_version(version) == parse_version(__version__):
        return " (latest)"
    return ""
