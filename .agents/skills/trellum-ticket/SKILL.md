---
name: trellum-ticket
description: "End-to-end story/ticket pickup workflow for Trellum — single task or multi-task batch. Uses low-cost flash/Hydrogen subagents for research and visual QA, pauses on open questions, runs targeted verification, and cleans up worktrees/artifacts afterward. Use when picking up a backlog story, GitHub issue, or Obsidian task."
autoInvoke: true
priority: high
triggers:
  - "pick up"
  - "start story"
  - "work on story"
---

# Trellum Ticket Pickup Workflow

## Single Ticket / Story

1. **Read & research (keep parent context lean):**
   - Read the story/issue and delegate initial codebase exploration to a `Model: "flash"` subagent: locate the exact Django views/templates/JS/tests or `trellum/` modules in parallel and return a short brief (files, line numbers, relevant docs, and any ambiguities).
   - Never read `apps/core/tests/portal_e2e/routes.json` (917 KB) or `CHANGELOG.md` in full — query `routes.json` via `manifest.py` / `rg` and read only lines 1–40 of `CHANGELOG.md`.
   - For framework work inside `trellum/`, query `python -m trellum guide <topic>` instead of loading `trellum/docs/GUIDE.md` or `trellum/README.md` wholesale.

2. **Gate on open questions:**
   - If the story has unresolved UX, permission, or migration decisions, stop and ask concisely (with recommended defaults) before writing code.

3. **Implement in a task branch/worktree (never on `main`):**
   - Keep the change minimal and scoped to one concern.
   - Add logic/PostgreSQL tests (and one Chromium desktop check for new UI).
   - Add an `[Unreleased]` entry at the top of `CHANGELOG.md` if user-facing.

4. **Verify:**
   - Follow `.agents/skills/verify-change/SKILL.md` (targeted local tests + `makemigrations --check`, offloading `portal` suite and desktop/mobile `.png` inspection to a `flash` subagent).

5. **Clean up after merge:**
   - Follow `.agents/skills/cleanup-after-task/SKILL.md` once merged or settled.

## Multi-Ticket Batch

- Triage stories first: separate **ready & independent** stories from **needs decision** and **overlapping files**.
- Spawn up to **3–4 parallel workers** via `delegate_task(..., isolation: "worktree")` for independent stories; run overlapping stories sequentially.
- Integrate each passing branch onto `main` promptly and clean up its worktree immediately.
