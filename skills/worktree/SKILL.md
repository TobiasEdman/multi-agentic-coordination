---
name: worktree
description: Isolate a writing session in its own Git worktree when another session may share the current checkout. Use after a concurrency warning or before an intentional parallel workstream; never move or destroy uncommitted work silently.
---

# Worktree

Inspect the repository, current worktree list, branch, and dirty state. If work
is uncommitted, stop and ask how it should be handled. Reuse an existing
worktree for the same task; otherwise create a sibling worktree on a dedicated
branch using the repository's branch convention.

Report the new path and branch. The user opens the runtime in that directory;
do not assume the current session can change its bound working directory.
Cleanup is a separate explicit operation and must not delete unmerged work.

