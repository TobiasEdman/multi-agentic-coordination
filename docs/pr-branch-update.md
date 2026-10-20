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
- **The author and parent order are expected, not yet observed.** GitHub's
  documentation states neither. The bot noreply author is how the App's
  existing integration commits are recorded, and head-then-base is the order
  of a branch update created through the web UI. This repository has not yet
  observed an App-initiated update live. If GitHub records another author or
  order, the command reports `uncertain` rather than success, and the checks
  must be revisited against that first live receipt.
- No rebase, force-push, landing on the protected branch, or integration.
  Same-repository `agent/*` heads only.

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
