---
name: trellum-ticket
description: "End-to-end story/ticket pickup workflow for Trellum — single task or multi-task batch. Uses the repository delegation workflow, resolves open decisions, runs targeted verification, and cleans up worktrees and artifacts afterward. Use when picking up a backlog story, GitHub issue, or Obsidian task."
autoInvoke: true
priority: high
triggers:
  - "pick up"
  - "start story"
  - "work on story"
---

# Trellum Ticket Pickup Workflow

Follow the [repository delegation rules](../../../AGENTS.md#delegation).

## Single Ticket / Story

1. **Read and research the ticket**
   - Identify the affected code, tests, relevant docs and open decisions. Reuse earlier findings and include their file and line references in the implementation brief.
   - Never read `apps/core/tests/portal_e2e/routes.json` (917 KB), `CHANGELOG.md`, or other large files (`>15 KB`) in full — query `routes.json` via `manifest.py` / `rg`, read only lines 1–40 of `CHANGELOG.md`, and use grep + targeted `StartLine..EndLine` reads elsewhere. When editing a large file, also check its top declarations/imports and grep for any state variable, setting, or signal you modify within that file.
   - For framework work inside `trellum/`, query `python -m trellum guide <topic>` instead of loading `trellum/docs/GUIDE.md` or `trellum/README.md` wholesale.

2. **Gate on open questions:**
   - If the story has unresolved UX, permission, or migration decisions, stop and ask concisely (with recommended defaults) before writing code.

3. **Implement in a task branch/worktree (never on `main`):**
   - Keep the change minimal and scoped to one concern.
   - Add logic/PostgreSQL tests (and one Chromium desktop check for new UI).
   - Add a plain-language `[Unreleased]` entry at the top of `CHANGELOG.md` if user- or operator-facing (user outcome only — no file paths, CSS IDs, or internal symbols; note operator-setup prerequisites; follow `trellum/RELEASING.md` when consolidating for release).

4. **Verify:**
   - Follow the [verification skill](../verify-change/SKILL.md) for focused checks, visual QA and the final verification gate.

5. **Clean up after merge:**
   - Follow `.agents/skills/cleanup-after-task/SKILL.md` once merged or settled.

## Multi-Ticket Batch

- Triage stories first: separate **ready & independent** stories from **needs decision** and **overlapping files**.
- Apply the repository delegation rules to schedule and integrate the ready stories.
