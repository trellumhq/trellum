---
name: cleanup-after-task
description: "Post-task housekeeping for Trellum: removes stale .artifacts/ screenshots from the task, prunes merged local worktrees and branches safely (never force-deleting unmerged work). Run after a PR/branch is merged or when settling a finished task."
autoInvoke: true
priority: normal
triggers:
  - "clean up after task"
  - "cleanup task"
  - "prune worktrees"
---

# Cleanup After Task (Trellum)

Run this after a task branch is merged to `main` (or when explicitly asked to clean up finished work):

1. **Remove task artifacts (safe):**
   - Delete temporary screenshots/logs created by the task under `.artifacts/` and `.claude/.artifacts/` (never delete tracked files).

2. **Settle worktree & merged branch (strictly safe — never force-delete unmerged work):**
   - In T3 Code: prefer `t3_thread_organize` to settle the thread and its managed worktree.
   - In git:
     1. Run `git worktree prune` to drop stale/missing worktree registrations.
     2. Only remove a worktree if its branch is **already merged into `main`** (`git branch --merged main`) **and** `git -C <worktree> status --porcelain` is empty:
        `git worktree remove <path> && git branch -d <branch>`
     3. Never run `git branch -D` or `git worktree remove --force` without explicit user confirmation.

3. **Report:**
   - List removed worktrees, deleted merged branches, and freed artifact size — plus a count of any unmerged/dirty worktrees intentionally left untouched.
