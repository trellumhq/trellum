---
name: verify-change
description: "Cost-efficient verification workflow for Trellum changes: targeted local pytest with --reuse-db, makemigrations --check, and flash-delegated portal tests + desktop/mobile screenshot QA."
autoInvoke: true
priority: normal
triggers:
  - "verify change"
  - "run verification"
---

# Verify Change (Trellum)

1. **Fast local checks (in current thread):**
   - Targeted tests: `.venv/bin/python scripts/test.py local <touched_test_paths> --reuse-db`
   - Migration check (if models touched): `.venv/bin/python manage.py makemigrations --check`

2. **Broader test & visual QA (offload to `Model: "flash"` subagent):**
   - Only run `scripts/test.py portal` after user feedback is signed off (per `AGENTS.md`), delegating it to a `flash` subagent that returns pass/fail counts + failing test names only.
   - For UI changes, delegate desktop + mobile screenshot capture and inspection of `.artifacts/*.png` to a `flash` subagent so raw PNGs never bloat the main thread's context.
   - Return: commit SHA, exact commands run + pass/fail, visual QA verdict + screenshot paths, and any remaining open items.
