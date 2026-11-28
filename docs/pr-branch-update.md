# Bring an agent pull request current with its base

Strict branch protection requires a pull request to be current with `main`
before it can land. When the reviewing agent pushes that update commit itself,
the commit carries the reviewer's vendor attribution. `commit_runtimes` then
counts the reviewer as a PR author, and `select_author` refuses it as the
cross-vendor reviewer. Clicking **Update branch** in the web UI avoids that,
but it needs the human.

`PullBranchUpdateTransport` and `agentic-task author update-branch` let the
Coordinator GitHub App ask GitHub to do the update instead. GitHub authors
that commit as the App bot, `<bot_id>+<slug>[bot]@users.noreply.github.com`.
That domain maps to no vendor, so the update adds no runtime to the PR and the
other runtime stays eligible as the independent reviewer.

```bash
agentic-task author update-branch --owner TobiasEdman --repo multi-agentic \
  --repo-id <numeric id> --pull <N> --expected-head <full head sha> [--base main]
```

The command reads the same Coordinator App environment as `author pr` and
`author comment`: `AGENTIC_GITHUB_APP_ID`, `AGENTIC_GITHUB_INSTALLATION_ID`
and `AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE`.

## Operation

Binding uses the same read-only `gh` discovery as `agentic-task integrate`:
the repository id and node id, the PR, the live base ref, the bot user, and
the App node id from an App-authored comment on the PR. The command refuses
before minting if `--repo-id`, `--expected-head`, `--base` or the open state
disagree with those reads, if the head is not an `agent/*` branch, or if the
PR has no Coordinator App comment to read the App identity from. These reads
are plumbing, not authority. The transport re-verifies everything under App
authentication.

`open_publisher()` authenticates `GET /app` (id, node id, slug) and the
installation (id, App, slug, not suspended). It then mints one installation
token for the one repository and verifies its permissions and repository. It
verifies the bot user and the repository, including that the repository's
default branch is the bound base. It never refreshes the token.

`update()` reads the PR and refuses, without writing, unless all of these
hold:

- the head is in the same repository (fork PRs are refused);
- the PR is open and not merged;
- `head.ref` and `head.sha` equal the bound head;
- `base.ref` equals the bound base, which is the default branch;
- the live `git/ref/heads/<base>` equals the bound base SHA;
- `branches/<base>` reports `protected: true` at that SHA.

It then sends at most one request:

```text
PUT /repos/{owner}/{repo}/pulls/{number}/update-branch
{"expected_head_sha": "<bound head>"}
```

`update_attempted` is set before sending. GitHub answers `202 Accepted` and
updates asynchronously. The transport polls `GET` on the PR with bounded reads
(90 s deadline and a 3 s interval by default, both injectable) until the head
differs from the bound head. It then reads `git/commits/<new head>`. It
reports `confirmed` only if the parents are exactly `[bound head, bound base]`
in that order and the author e-mail is the bot's noreply address.

`close_publisher()` revokes the minted token and records `cleanup_state`
independently of the outcome. The CLI always calls it in `finally`.

## Permissions

The `pull-branch-update` profile requests exactly `contents:write`,
`metadata:read` and `pull_requests:write`. GitHub's documentation says an App
calling update-branch must be able to write the head repository's contents.
`pull_requests:write` covers the PR itself. The transport admits only its
fixed GETs and the single PUT. Generic requests, ref, check, review and
comment writes, and a second mint are all denied.

If the installation has not been granted `contents:write`, the mint is
refused and the command reports `pull_branch_update_permission_unavailable`.
It does not request other grants or change the installation; that is a human
step.

## Outcomes

The command prints one JSON line:

```json
{"cleanup_state": "completed", "expected_head": "...", "new_head": "...",
 "outcome": "confirmed", "parents": ["<head>", "<base>"], "pull": 217, "reason": null}
```

| Outcome | Exit | Meaning |
|---|---|---|
| `confirmed` | 0 | The new head is the bot's update commit on exactly the bound head and base. |
| `refused` | 1 | Nothing was written: a precondition failed, or GitHub answered 422 (`pull_branch_update_rejected_422`). |
| `uncertain` | 1 | The PUT was attempted and the effect could not be confirmed. |
| — | 2 | Usage or configuration error; nothing was read from GitHub. |

GitHub returns 422 when `expected_head_sha` no longer matches, when there is
nothing to update, or on validation failure. It rejects these before changing
the branch, so they are reported as refusals.

`uncertain` covers a lost or malformed PUT response, any other error status,
a deadline without a head change, a failed read after the PUT, and a new head
whose parents or author are not the expected ones. **The update may have
happened.** Keep the JSON line as the receipt. Read the PR and its head
commit, and never re-run the command automatically. A later run is a new
decision with `--expected-head` set to the head you have just inspected.

## Limits

- **No atomicity beyond `expected_head_sha`.** It pins the head, not the
  base. If `main` moves between the pre-write check and GitHub's update, the
  update commit lands on the newer base. The parent check reports that as
  `uncertain`. It is detected, not prevented.
- **Attribution of a concurrent change is not proven.** Another actor can
  produce an equivalent commit in the polling window. The author check makes
  that unlikely to read as `confirmed`, but it is not an exclusive lock.
- **A confirmed update does not prove CI ran or passed**, and it does not
  carry a review forward. The update creates a new head. Any verdict or human
  approval bound to the old head no longer applies, and the review must bind
  the new head.
- **The author and parent order are observed, not documented.** GitHub's
  documentation states neither. All 68 App update commits in this
  repository's history on 2026-11-16, from `a741d3b0` on #226 (2026-10-20) to
  `5e7aa847` on #325, have the bot noreply author, the committer
  `GitHub <noreply@github.com>`, head then base as parents, the message
  `Merge branch 'main' into <head>` with no body, and the tree of the
  conflict-free merge of their parents. If GitHub ever records another
  author or order, the command reports `uncertain` rather than success.
- No rebase, force-push, landing on the protected branch, or integration.
  Same-repository `agent/*` heads only.

## Doctor

`agentic-task doctor` requires `Verified-by:` and `Co-Authored-By:` trailers
on every commit of an agent branch, and the update commit has neither. Doctor
skips the trailer checks for a commit that passes the transport's own
predicate, `github_app.branch_update_mismatch`. Doctor binds the head to the
commit's one parent on the branch and the base to its one parent on the
base, and the predicate then requires exactly those two parents, head first,
and the bot's noreply address as author. The bot is the Coordinator login;
the numeric id in its address is not checked, because doctor is offline and
update-branch reads the id live. Doctor also requires that:

- the committer is `noreply@github.com`, which keeps out merges made locally
  under the bot's name, as four in this repository's history were;
- the tree is the conflict-free merge of the two parents, from
  `git merge-tree --write-tree` (git 2.38 or later), so the commit has no
  change of its own.

Author and committer are only text in a local commit, so none of this proves
who made it. It is hygiene, like the trailer check itself. Fetch the base
before running doctor: against a stale local `origin/main`, an update's base
parent counts as a branch commit, and doctor reports the trailer errors as
before. Git older than 2.38 does the same.

`git merge-tree --write-tree` writes the merged tree's objects to the
repository's object store, and it needs the parents' merge base. In a
read-only checkout it may fail, and a shallow clone without the merge base
does fail. Either way the check fails closed: the update gets the trailer
errors as before, and nothing is wrongly exempt. A partial clone may fetch
missing blobs from its remote.

## Why this preserves reviewer independence

`verdict_publication.commit_runtimes` reads each PR commit's author e-mail
domain and its `Co-Authored-By` trailer domains. The App's update commit has a
`users.noreply.github.com` author and GitHub's default message, which has no
trailer, so it contributes no runtime. A test pins
`commit_runtimes([{"commit": {"author": {"email":
"322525577+multi-agentic-coordinator[bot]@users.noreply.github.com"},
"message": "Merge branch 'main' into agent/x"}}]) == set()`.

Until a release includes this command, run it from source on `main`, with
the service extra installed (`uv sync --extra dev --extra service`):

```bash
PYTHONPATH=src .venv/bin/python -m agentic_task.cli author update-branch ...
```
