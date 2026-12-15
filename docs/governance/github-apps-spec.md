# GitHub Apps specification — task 0007 blocker #5

Exact creation parameters for the three GitHub App identities that replace
today's shared `TobiasEdman` actor in cross-vendor review. Authored by the
task 0007 session; the `lessons-repo` session turns this into the
click-by-click guide and assists creation. Tobias performs the browser steps.

**Scope boundary (binding).** Per
[`protocol-v1.md` → Merge-authority modes](protocol-v1.md): on a
personal-account repository these Apps provide *audit actor separation only* —
reviews and comments become formally attributable to a distinct non-human
actor bound to an exact SHA. They do **not** create app-only push protection,
and they never move a personal repository out of the human merge gate mode.
Do not describe or configure them as app-only security.

## App 1 — neutral coordinator

| Field | Value |
|---|---|
| Display name | `Multi-Agentic Coordinator` |
| Slug (derived) | `multi-agentic-coordinator` |
| Homepage URL | `https://github.com/TobiasEdman/multi-agentic-coordination` |
| Webhook | **Disabled** at creation. The v4 delivery layer polls with authenticated watchers; a webhook endpoint is added only when the governance service is deployed with a public HTTPS origin. |
| Repository permissions | `contents: write`, `statuses: write`, `checks: write`, `metadata: read`, `pull_requests: read` — exactly the `INSTALLATION_PERMISSIONS` allowlist in `src/agentic_task/github_app.py`; the transport rejects tokens with any other permission set. |
| Organization/account permissions | None |
| Subscribe to events | None |
| Where can it be installed | Only on this account |

This is the future service identity (the pilot's `example-consumer-governance`
pattern). Until an approved organization-owned target exists it stays
passive: installed but unused for merge authority. Note that autonomy
activation later also requires the separate read-only **policy verifier**
App (`administration: read`, `contents: read`, `metadata: read` —
`POLICY_VERIFIER_PERMISSIONS`); that fourth identity is out of scope for
blocker #5 and is created only together with the org-owned target.

## App 2 — Claude reviewer

| Field | Value |
|---|---|
| Display name | `Multi-Agentic Reviewer Claude` |
| Slug (derived) | `multi-agentic-reviewer-claude` |
| Homepage URL | `https://github.com/TobiasEdman/multi-agentic-coordination` |
| Webhook | Disabled |
| Repository permissions | `pull_requests: write`, `contents: read`, `metadata: read` |
| Organization/account permissions | None |
| Subscribe to events | None |
| Where can it be installed | Only on this account |

## App 3 — Codex reviewer

Identical to App 2 except:

| Field | Value |
|---|---|
| Display name | `Multi-Agentic Reviewer Codex` |
| Slug (derived) | `multi-agentic-reviewer-codex` |

Reviewer Apps deliberately have **no** `contents: write`, no `checks`, no
`statuses`: they can read a diff and post SHA-bound reviews/comments, nothing
else. One runtime must never hold the other runtime's key; that separation is
what makes a cross-vendor PASS formally attributable.

## Installation targets

Install each App on **selected repositories only** (never "all repositories"):

1. `TobiasEdman/multi-agentic-coordination` — all three Apps.
2. `TobiasEdman/lessons-repo` — reviewer Apps (coordinator optional).
3. Fleet repositories are added per repo when their cross-vendor review is
   activated; no bulk install.

Record the numeric App IDs and per-repo installation IDs in the non-secret
environment layer (`deploy/compose.env.example` naming pattern):

```
AGENTIC_GITHUB_APP_ID / AGENTIC_GITHUB_INSTALLATION_ID          # coordinator
AGENTIC_REVIEWER_CLAUDE_APP_ID / AGENTIC_REVIEWER_CLAUDE_INSTALLATION_ID
AGENTIC_REVIEWER_CODEX_APP_ID / AGENTIC_REVIEWER_CODEX_INSTALLATION_ID
```

## Private key paths

Generate one private key per App in the App settings page, download once,
then store it at rest exactly like `deploy/secrets/README.md` prescribes:
owner-only `0700` directory, `0600` file, distinct inode per key, never in
Git, never in an env *value* (paths only), never hard-linked.

Local phase (Tobias's workstation, before the service host exists):

```
~/.agents/secrets/github-apps/                                (0700)
  multi-agentic-coordinator.private-key.pem                   (0600)
  multi-agentic-reviewer-claude.private-key.pem               (0600)
  multi-agentic-reviewer-codex.private-key.pem                (0600)
```

Service phase (deployed governance host): the coordinator key moves to the
existing `AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE` Compose secret
(`/absolute/operator/secrets/github_app_private_key.pem`). Reviewer keys stay
on the host account that runs the respective runtime; they are never mounted
into the service container and never given to a worker or model process
(same rule as `deploy/secrets/README.md` for the App key).

## Constraints the guide must preserve

- Cross-runtime key isolation: the Claude runtime host account must not be
  able to read the Codex reviewer key and vice versa.
- Tokens are minted per repository via the App installation flow
  (`github_app.py` enforces single-repository token responses); no PAT and
  no OAuth user token anywhere in this flow.
- A reviewer App PASS is evidence *input*, not merge authority: authority
  still requires the ApprovalEngine identity controls plus the deployed
  governance stack, and on personal repositories always ends in a human
  merge.
