---
name: verify-change
description: "Trellum verification workflow for focused tests, migration checks, desktop and mobile visual QA, and final portal verification."
autoInvoke: true
priority: normal
triggers:
  - "verify change"
  - "run verification"
---

# Verify Change (Trellum)

Follow the [repository delegation rules](../../../AGENTS.md#delegation) and
[verification order](../../../AGENTS.md#workflow). Run commands in the project's
Python environment.

1. **Run focused checks during implementation**
   - Run `python scripts/test.py local <touched_test_paths> --reuse-db` for
     affected portal behavior, permissions, persistence and recovery. Add
     `--create-db` when a schema change requires rebuilding reused databases.
     Run relevant syntax checks and `python manage.py makemigrations --check`
     when models change.
   - For UI changes, compare rendered pages with `main` on desktop and mobile
     before review. Report the visual QA verdict and screenshot paths.
2. **Verify the integrated candidate after user feedback**
   - Provide the working local instance and address feedback with focused
     rechecks. Run broad checks earlier only when explicitly requested.
   - After the user tries the feature and agrees the flow works, run
     `python manage.py makemigrations --check` and, for broad changes,
     `python scripts/test.py portal` on the integrated candidate. Repeat broad
     checks only when changes, failures or unresolved concerns justify it.
   - Report the commit SHA, exact commands and results, failing tests, and
     any remaining issues.
