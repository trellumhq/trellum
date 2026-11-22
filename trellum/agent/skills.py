"""Bundled agent skills: single source of truth for CLI installs, guides and Portal."""
from __future__ import annotations

import os
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent

#: Built-in skill slugs (directory names under ``trellum/skills/``) paired with
#: their ``trellum guide <topic>`` key and one-line summary.
SKILL_TOPICS: dict[str, tuple[str, str]] = {
    "analyst": (
        "trellum-analyst",
        "Senior BI analyst workflow: sanity checks, root-cause decomposition, ratio rigor",
    ),
    "design": (
        "trellum-design",
        "Report design and layout: inverted pyramid, crisp headers, visual curation",
    ),
}

#: Consumer-project skill directories written by ``trellum init`` / ``setup project``.
#: ``.agents/skills`` follows the open Agent Skills convention; ``.claude/skills``
#: is discovered natively by Claude Code (mirroring AGENTS.md + CLAUDE.md).
SKILL_ROOTS: tuple[str, ...] = (".agents/skills", ".claude/skills")


def skill_path(slug: str) -> Path:
    return PACKAGE_ROOT / "skills" / slug / "SKILL.md"


def read_skill(slug: str) -> str | None:
    try:
        return skill_path(slug).read_text(encoding="utf-8")
    except OSError:
        return None


def strip_frontmatter(text: str) -> str:
    """Return the Markdown body after an optional leading YAML frontmatter block."""
    if not text.startswith("---\n"):
        return text.strip()
    end = text.find("\n---\n", 4)
    if end == -1:
        return text.strip()
    return text[end + 5:].strip()


def _has_symlink_ancestor(root: Path, target: Path) -> bool:
    cur = target
    while True:
        if cur.is_symlink():
            return True
        if cur == root or cur == cur.parent:
            return False
        cur = cur.parent


def write_skill_files(root: str | os.PathLike[str]) -> list[tuple[str, str]]:
    """Install bundled skills into *root* without overwriting user-edited copies."""
    root = Path(root)
    results: list[tuple[str, str]] = []
    for slug, _ in SKILL_TOPICS.values():
        content = read_skill(slug)
        if content is None:
            continue
        norm_expected = content.replace("\r\n", "\n")
        for base in SKILL_ROOTS:
            rel = f"{base}/{slug}/SKILL.md"
            path = root / rel
            if _has_symlink_ancestor(root, path):
                results.append((rel, "unreadable"))
                continue
            if not path.exists():
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8")
                except OSError:
                    results.append((rel, "unreadable"))
                else:
                    results.append((rel, "created"))
                continue
            try:
                existing = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                results.append((rel, "unreadable"))
                continue
            if existing.replace("\r\n", "\n") == norm_expected:
                results.append((rel, "current"))
            else:
                results.append((rel, "kept"))
    return results


def remove_skill_files(root: str | os.PathLike[str]) -> list[tuple[str, str, str]]:
    """Remove unmodified bundled skills from *root*, cleaning empty skill dirs."""
    root = Path(root)
    rows: list[tuple[str, str, str]] = []
    for slug, _ in SKILL_TOPICS.values():
        content = read_skill(slug)
        norm_expected = content.replace("\r\n", "\n") if content is not None else None
        for base in SKILL_ROOTS:
            rel = f"{base}/{slug}/SKILL.md"
            path = root / rel
            if _has_symlink_ancestor(root, path):
                rows.append((rel, "kept", "symlink; left untouched"))
                continue
            if not path.is_file():
                rows.append((rel, "absent", ""))
                continue
            try:
                existing = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                rows.append((rel, "unreadable", "not valid UTF-8 text or not readable; left untouched"))
                continue
            if norm_expected is not None and existing.replace("\r\n", "\n") == norm_expected:
                path.unlink()
                _prune_empty_dirs(root, path.parent)
                rows.append((rel, "deleted", ""))
            else:
                rows.append((rel, "kept", "edited since setup; left untouched"))
    return rows


def summary_lines(done: list[str]) -> list[str]:
    if not any(n.endswith("/SKILL.md") for n in done):
        return []
    slugs = ", ".join(slug for slug, _ in SKILL_TOPICS.values())
    return [f"  skills    {', '.join(SKILL_ROOTS)}  ({slugs})"]


def _prune_empty_dirs(root: Path, directory: Path) -> None:
    """Remove empty directories up to (not including) *root*; never follow symlinks."""
    cur = directory
    while cur != root and cur != cur.parent:
        if cur.is_symlink():
            return
        try:
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent
