# Conventions (multi-agent extension) — cross-runtime coordination spec

Extends [`conventions-base.md`](conventions-base.md). **Read base first**; this file only adds the cross-runtime layer for repos coordinating multiple agent runtimes (Claude Code, OpenAI Codex CLI, Mistral via OpenCode, …) against the same codebase.

If your repo has only one runtime, you don't need this file — the base spec is sufficient.

Source spec: [`docs/specs/tier2_multi_agent.md`](specs/tier2_multi_agent.md) (v2, multi-vendor).

## Contents

1. [Vendor neutrality (cross-runtime)](#vendor-neutrality)
2. [Attribution — multi-vendor trailers](#attribution-extended)
3. [Branch-per-agent (runtime-aware)](#branch-per-agent-extended)
4. [File locks — `.agents/tasks/`](#file-locks)
5. [Writer/reviewer (runtime tagging)](#writer-reviewer-extended)
6. [Agent-as-CI-bot — risk-tier × lens × model](#agent-as-ci-bot-extended)
7. [Shared context (cross-runtime)](#shared-context-extended)
8. [Non-goals (multi-agent-specific)](#non-goals-extended)
9. [Claim the work object before editing it](#claim-before-editing)
10. [A transported decision carries its evidence](#transported-decisions)
11. [Cooperation tiers — what a repository class gets](#cooperation-tiers)

---

## <a id="vendor-neutrality"></a>1. Vendor neutrality (cross-runtime)

The toolkit assumes **three runtimes** running in parallel against the same repo: Claude Code, OpenAI Codex CLI, Mistral via OpenCode. The spec is shared; runtimes are interchangeable.

Two invariants follow:

- **Conventions are vendor-neutral by default.** File paths, schemas, branch names, trailer formats — none of these embed Claude-specific assumptions. Vendor-specific implementations live in clearly-named addenda (`CLAUDE.md`, `CODEX.md`, `MISTRAL.md`) or under per-runtime directories (`~/.claude/hooks/` is fine; `.agents/prompts/` is fine; `.claude/agents/` for shared content is *not*).
- **Coordination via git, not runtime.** Two agents on different runtimes can't talk to each other directly. They can both read `.agents/tasks/*.json` and `git log`. Everything coordinated between agents goes through one of those two.

When in doubt: would this convention still make sense if the only runtime were Codex? If the answer is "no, the convention bakes in Claude Code", refactor before merging.

(This is the cross-runtime version of `conventions-base.md` §1 *Runtime neutrality*. Base says "don't bake in any one runtime"; this section says "and assume three are running in parallel".)

## <a id="attribution-extended"></a>2. Attribution — multi-vendor trailers

Replaces base §4. The base form (`Co-Authored-By: Claude Opus 4.6 …`) is the single-runtime case. With multiple runtimes, every commit ends with one of the trailers below — the **agent** is `author` and committer (`claude-agent`, `codex-agent`, …), and the trailer names the exact model that wrote it.

Per [spec §G](specs/tier2_multi_agent.md#g-trailer):

| Runtime | Trailer |
|---|---|
| Claude  | `Co-Authored-By: Claude Opus 4.6 <noreply@anthropic.com>` (or `Assisted-by:` per anthropics/claude-code#36105) |
| Codex   | `Co-Authored-By: Codex GPT-5 <noreply@openai.com>`, `Assisted-by: Codex GPT-5 …`, or `Codex-Generated: <model-id>` |
| Mistral | `Co-Authored-By: Mistral Large 3 <noreply@mistral.ai>` (TBD — Mistral has no first-party convention yet) |

The trailer names the **exact model** as the runtime reports it, not the
generic vendor name — a generic `Co-Authored-By: Claude` under-specifies who
wrote the change and defeats the point of the trailer.

Validation: the user-level `co-authored-by` hook checks it on every commit, and the merge gate reads the vendor from each PR commit's author e-mail or trailer. The repository no longer ships `hooks/co-authored-by-dual.sh`: it was never wired into any repository or CI, so it was removed on 2026-11-05.

## <a id="branch-per-agent-extended"></a>3. Branch-per-agent (runtime-aware)

Replaces base §5 *Branch-per-agent*. Base form is `agent/<initials>/<area>-<slug>`; the runtime-aware form inserts `<runtime>`:

```
agent/<initials>/<runtime>/<repo-area>-<short-slug>
```

Examples:

- `agent/te/claude/rag-bm25-bench`
- `agent/te/codex/agentic-cli-rewrite`
- `agent/te/mistral/private-repo-dk-extract`

`<runtime>` is mandatory in this form — `git branch --list 'agent/te/codex/*'` then filters per model. Initials still belong to the human, not the agent.

**What the `agent/` prefix is for.** It is a namespace, not evidence. The
Coordinator App's write operations are confined to it: `agentic-task author
pr` opens pull requests only from `agent/<initials>/<runtime>/<slug>` heads
and `author update-branch` refreshes only `agent/*` heads, so the App can
never push to a person's branch or to one it cannot attribute. It also lets
a ruleset, or `git branch --list 'agent/**'`, address every agent branch at
once. Nothing in it proves who wrote the commits; the attribution trailers
(§2) are that evidence, in both forms below.

**Reading the author runtime.** `agentic-task queue` and `dispatch` read the
runtime from the segment after the initials in either form: this one, or the
short `<initials>/<runtime>/<slug>` of the workshop template
(`te/claude/measure`). A repository on the short form needs no renaming to
be dispatched. A name with no known runtime in that position (`main`,
`feature/x`) declares none, and so does a name under a reserved autonomous
prefix below whatever its slug contains (`claude/codex/x` is Claude's
unattended branch, not codex's); the queue then leaves the next owner
unassigned rather than guess. A wrong name is a wrong declaration in both
forms: `fix/claude/x` declares claude exactly as `agent/fix/claude/x` would.
Only the App's write operations above keep requiring the `agent/` form.

Reserved prefixes for **fully autonomous PRs** (cloud sessions, scheduled tasks): `claude/<slug>`, `copilot/<slug>`, `codex/<slug>`. They distinguish "I drove" from "the model ran unattended."

## <a id="file-locks"></a>4. File locks — `.agents/tasks/`

Repo-committed JSON, one file per task. The deterministic remote ref
`refs/heads/agentic-task/claims/<task-id>` is the authoritative lock and is
updated with an exact compare-and-swap. Different feature branches therefore
cannot both acquire the same task. Local-only repositories use an atomic
common-directory ref. Claims are task-level and do not infer path ownership.
Each remote task commits the credential-free `sha256:…` repository
discriminator printed by `agentic-task authority <repo> --remote <name>` as
`coordination_authority` (the field name is historical). It is a receipt
naming *where* arbitration happened, so different forks cannot masquerade as
the coordination repository without committing transport credentials.
Relative URLs, URL rewrites, and differing fetch/push targets are rejected.
The digest is copyable by anyone who knows the remote URL: it is not an
authentication, attestation, or merge authority. Autonomous flows require the
governance service's claim authority — claim id, fencing token, lease expiry,
and handoff binding — which only the service database can issue.

Spec: [`.agents/README.md`](../.agents/README.md). Schema: [`.agents/schema.json`](../.agents/schema.json), generated from [`agentic_task.schema.TASK_SCHEMA`](../src/agentic_task/schema.py).

Reference implementation: the `agentic-task` CLI in this repo (`agentic-task
authority|claim|list|complete|abandon <repo-path>`). Mutations require `AGENT_ID`,
`AGENT_RUNTIME`, and an explicit canonical `--remote` whenever the repository
has remotes. Other runtimes call it via their shell-tool equivalent rather than
reimplementing the protocol.

The earlier v1 phrasing of "file-lock convention via `.agents/<agent-id>.json`" (per-agent file) was rejected in plan v2 in favour of the per-task model — it scales to multi-vendor and matches the C-compiler pattern.

### Ending a claim: complete, abandon, re-claim

A claim ends in one of two ways, and only its claimant ends it: the same
`AGENT_ID` and `AGENT_RUNTIME` that the authoritative record names.

- `agentic-task complete <repo> <id> --remote <name>` — the work is done.
- `agentic-task abandon <repo> <id> --remote <name> --reason "<one line>"` —
  the claim is given up. The record becomes `status: abandoned` with
  `abandoned_at` and `abandon_reason`. Publication is the same
  compare-and-swap from the claim SHA as `complete`.
  - Through the ordinary CLI it uses Git `--force-with-lease`. This is the
    path for repositories without `.agents/toolchain-lock.json`, including
    multi-agentic itself.
  - The CLI also implements the App-backed path: prepare, push,
    `abandon <id> --remote <name> --resume`, with the same durable
    reservation, recovery and tombstone replay. The verified launcher
    dispatches both phases with the claim-authority binding exactly as it
    does `complete`: it mints the App token, runs the child, and revokes the
    token. Its grammar is strict: `abandon <repo> <id> --remote <name>`
    with either `--reason <one line>` or `--resume`, each option at most
    once. A repeated or unknown option, `--reason` together with
    `--resume`, or a reason the CLI would refuse is rejected before
    anything is minted.

  It refuses, changing
  nothing, when the caller is not the claimant, the task is not claimed or in
  progress, the claim ref is not an ancestor of the worktree, or the reason is
  missing; a ref that moves after it was read is never overwritten.

An abandoned task can be claimed again, by anyone, only by naming it:
`agentic-task claim <repo> --remote <name> --task-id <id>`. Plain `claim`
still selects pending tasks only. A re-claim swaps the existing claim ref from
the abandonment — it never creates one — and refuses unless that ref carries
exactly the local abandoned record and is an ancestor of the worktree. The
previous claimant, runtime, `claimed_at`, `abandoned_at` and `abandon_reason`
are appended to the record's `claim_history`, which only grows, and the new
claimant writes a fresh writer goal acknowledgement.

### Stale claims are reported, not expired

`agentic-task doctor <repo>` warns `stale-claim` for every claimed or
in-progress task whose last progress — the newest of `claimed_at`,
`updated_at` and the commit time of a local claim ref — is older than the
threshold, naming the claimant and the age. The threshold is 14 days, set with
`--stale-days N` or `AGENTIC_STALE_CLAIM_DAYS`. The report is offline: it
reads the task records and locally present claim refs and says that remote
claim refs were not consulted. It changes nothing.

Claims still have **no automatic expiry and no takeover**. A stale claim is a
prompt to ask its claimant to abandon it, not permission to claim over it.
Expiry and takeover need server time and fencing, which arrive with the shared
coordination service (phase P1); until then the claim ref is the only lock,
and only its owner releases it.

### Trivial lane — when claim + handoff are skipped

Coordination ceremony must be proportional to corruption risk. A change may
take the **trivial lane** — branch + PR only, no task file, no claim ref, no
handoff — when *all* of the following hold:

1. It touches only documentation, evidence records, or archived artifacts —
   never code, tests, schemas, CI workflows, hooks, or anything under a
   governance/protected-policy path.
2. It is at most 2 files and at most 100 changed lines.
3. It does not change the meaning of an existing convention or policy
   document (wording fixes yes; rule changes no).
4. No other agent plausibly works on the same files right now (check open
   claims and live sessions; when uncertain, claim).

Anything outside these bounds takes the full claim lane. Legal, privacy,
publication, and security clearances are never trivial regardless of size.

### Evidence proportionality

Machine-verifiable facts (hashes, counts, per-file tables, verification
transcripts) belong in JSON files or CI artifacts, where a machine rechecks
them. Prose documents state only the risk taken, the decision made, and a
pointer to the machine evidence. Append-only evidence logs must keep a short
"current status" box at the top so a reader never reconstructs state from the
full history. Evidence about evidence (closure records of closure records) is
not written: when a chain terminates, its last real-world effect is the
terminal record.

## <a id="writer-reviewer-extended"></a>5. Writer/reviewer (runtime tagging)

Extends base §7. Base comment format is `[<lens>] <verdict>` (single runtime). With multiple runtimes reviewing the same PR, the format becomes:

```
[<runtime>/<lens>] <verdict>
```

So 3 runtimes × 3 lenses = 9 distinguishable summary comments on a PR. Reviewer prompts in `.agents/prompts/` are unchanged (already vendor-neutral); only the comment-prefix convention extends.

## <a id="agent-as-ci-bot-extended"></a>6. Agent-as-CI-bot — risk-tier × lens × model

Extends base §8. Base specifies the lens dimension (gated by risk-tier classifier); this section adds the **model** dimension as a matrix axis:

- Claude always runs where its credential exists. Codex joins the `model` matrix only when the repository opts in (variable `CODEX_REVIEW_ENABLED=true` plus secret `OPENAI_API_KEY`); its lens output is prefixed `[codex/<lens>]`. Mistral is still a placeholder.
- This lane is advisory and never a merge-gate verdict. The authoritative cross-vendor approval is a Coordinator-carried `VERDICT` line; see [`cross-vendor-review.md`](cross-vendor-review.md) for publishing it and for the human-only setup steps.
- Token-budget routing per tier (trivial → 1 model; full → all 3) is a v3 concern.

Workflow file: [`.github/workflows/agent-review.yml`](../.github/workflows/agent-review.yml). When new model rows land, the review step needs to load reviewer prompts from `.agents/prompts/` (vendor-neutral path), not `.claude/agents/` as the plan §C.2 draft YAML suggests.

**Complementary mechanism — contract tests.** Reviewer agents catch human-style problems (quality, security, docs); they don't catch API drift between agent-pair branches. When pair A ships `agent/te/claude/api-...` and pair B ships `agent/te/codex/ui-...` consuming the same OpenAPI spec, a contract-test workflow runs schemathesis against the live API and flags any deviation from the published spec as a red CI check. See [`contract-tests.md`](contract-tests.md) and the template at [`templates/_github/workflows/contract-tests.yml.tmpl`](../templates/_github/workflows/contract-tests.yml.tmpl). Enable in target repos that ship a machine-readable contract; skip otherwise.

## <a id="shared-context-extended"></a>7. Shared context (cross-runtime)

Extends base §9. Base mentions filesystem + MCP as the two channels. With multiple runtimes consuming the same MCP server (e.g. rag-repo for project-doc search), additional discipline applies on what does **not** travel cross-vendor:

- **Claude-specific MCP tools** (e.g. `mcp__github_inline_comment__create_inline_comment`). Reviewer prompts must not hardcode tool names — name the *capability* and let each runtime adapter map.
- **Claude Code's `Skill` system, `~/.claude/` filesystem, the harness echo-back conventions.** Those belong in `CLAUDE.md`, not in shared `.agents/prompts/` or `docs/conventions-*.md`.
- **Runtime-specific session/checkpoint formats.** A Codex session resume file isn't readable by Claude Code and vice-versa.

The rag-repo MCP server (lives in `lessons-repo/`) is the canonical shared knowledge layer; all three runtimes consume the same server but each runtime's adapter handles tool-name mapping.

## <a id="non-goals-extended"></a>8. Non-goals (multi-agent-specific)

Extends base §10. Base lists "no DOCX/PDF in `.agents/`" and "no secrets in commits". Multi-agent-specific non-goals:

- **No vendor-specific tool names in shared prompts.** If a tool is Claude-only, name the *capability* in the prompt and let the per-runtime adapter map to the actual tool (see [`.agents/prompts/`](../.agents/prompts/) and the `agent-review.yml` workflow).
- **No "smart" auto-resolving of task claims.** If two agents claim the same
  task, the exact authority-ref compare-and-swap permits one winner. A loser
  keeps its local metadata commit and reconciles explicitly from its exclusively
  owned clean worktree. Ambiguous transport outcomes are resolved by rereading
  the authority ref and otherwise fail closed. Never reset or rebase a caller's
  working tree automatically, and do not merge conflicting `claimed_by` fields.

## <a id="claim-before-editing"></a>9. Claim the work object before editing it

A branch push is not a claim. Two sessions produced independent corrections for
the same two findings on one pull request, neither aware of the other: 55 lines
and 391 lines, siblings of the same parent, conflicting in both shared files.
Resolving it cost a full comparison round, and the comparison showed the smaller
one carried three fail-opens and two false refusals the larger did not.

Before editing a work object, record the claim where the other session will
look -- the durable record, not a local branch. The cost of the claim is one
append; the cost of skipping it was a discarded correction and a review round
spent choosing between two.

## <a id="transported-decisions"></a>10. A transported decision carries its evidence

A canonical verdict may be produced by one runtime and published by another --
for instance a read-only reviewer launched by the counterpart runtime, whose
report is transported through the Coordinator App. That is legitimate, and
twice in this repository it was the only way a review happened at all.

It is also unverifiable without evidence, and a verdict attributed to a runtime
that cannot be checked is indistinguishable from a forged one. A transported
decision therefore carries three artifacts, as a requirement rather than a
courtesy:

- the **report digest**, stated in the reasoning comment and matching the
  retained original byte for byte;
- a **process receipt** binding the repo-qualified work object
  (`owner/repo#number`) and the full canonical tuple -- the reviewed head SHA,
  the `baseRefName` and the base SHA -- together with the mode, the exit status
  and the elapsed time. All three tuple fields are required, per
  [`comms-protocol-rules.md`](governance/comms-protocol-rules.md) rule 3(a):
  a head alone does not say which base was examined, because the target branch
  can advance while that head stays unchanged;
- a **tool audit** showing the call set, scored on what each call did rather
  than on the tool it used. A read-only review performs no mutation -- no
  write or edit, no state-changing command, no installation or dependency
  change -- and no access unrelated to the reviewed object. Audited read-only
  operations are permitted: local inspection such as `git show`, `git diff`
  and `rg`, and authorised read-only GitHub reads of the reviewed object,
  including the target-branch ref read that rule 3(a) requires. The canonical
  `savant-reviewer` and `doc-qa` personas are read-only reviewers that
  nonetheless list `Bash` in their `tools:` frontmatter, so banning the tool by
  name bans the repository's own shipped reviewers. A
  session under a stricter mandate -- offline, or confined to a supplied
  bundle -- keeps that mandate, and its audit records the narrower set it
  actually used.

The resident session of the attributed runtime should check all three before
treating the decision as its own runtime's -- including that the receipt's work
object and canonical tuple are identical to the published verdict line's -- and
say on the thread that it did.
Transport is not authorship: the comment states which runtime decided and which
transported, and the carrier authenticates neither.

## <a id="cooperation-tiers"></a>11. Cooperation tiers — what a repository class gets

Not every repository needs the whole system. A **cooperation tier** is the
smallest set of mechanisms from this spec that a repository class needs for
two runtimes to work in it as writer and reviewer. A repository is in exactly
one tier at a time and declares it in the **Repo identity** section of its
`AGENTS.md` as `**Cooperation tier:** <n> — <name>`. Changing the tier is a
reviewed change to `AGENTS.md`, not an installer side effect. Higher tiers
include the lower ones. The plan that introduced the tiers, with the
co-development items and Tobias's open decisions, is an internal record and
is not published.

| Tier | Repository class | The two runtimes | Mechanisms from this spec | Withheld |
|---|---|---|---|---|
| **0 — local study** | docs-first, no remote by the repository's own rule; one folder per study | one drafts a study (question, sources, synthesis), the other reviews source fidelity and reasoning; both record claims and handoffs locally | §4 claims and handoffs (coordination profile), `tell` for collisions, a study handoff and a review record per study (schema: plan item 2) | PRs, canonical verdicts, CI, the Coordinator App; the handoff files are the record |
| **1 — private text with a remote** | articles, proposals, memos; private; the content is the product | writer/reviewer through PRs on the private remote with the docs lens and a source-fidelity lens; the reviewer integrates | §§1–5, 9–10; the proposed `text` installer profile (the review profile's static resources plus a text CI: references, links, forbidden content, structure) as required checks; the merge gate | a hosted model review lane by default: drafts leave the machine only if the repository opts in; mutation evidence; release profiles |
| **2 — experiment** | code without operating duty; results matter, uptime does not | full code writer/reviewer with tests and classify; pragmatic and security lenses as the risk classifier selects; experiments handed off as hypothesis, data, method, result, verdict | §§1–6, 9–10; the proposed `experiment` installer profile; tests and classify as required checks; the merge gate; the repository's installer manifest and trusted receipt | merge-ref reporter, recheck, carry-forward, release profiles, deployment and release acceptance records |
| **3 — production** | code with operating duty: deploys, installs, consumers | everything in Tier 2 plus mutation evidence for guards, the merge-ref reporter, recheck, carry-forward when enabled, release profiles with receipts, installation and native acceptance | the whole spec | nothing |

Two rules hold in every tier. **Independence follows the people and
vendors of the repository** ([`people.md`](people.md)): with one person on
the protected base roster (or no roster), author and reviewer are different
runtimes, recorded in the handoff in Tier 0 and bound by the canonical
verdict line in Tiers 1–3, exactly as before the roster existed. With two or
more people, a review counts when it comes from another person or their
agent, or from another vendor (a fresh session with another model when only
one vendor is available), and only a person other than the one who directed
the writing agent can approve the landing, with a formal review on the head;
an agent's review never lands a change. At Tier 3 this holds for every
change, docs-only included; at Tier 2 a change that touches documentation
only lands on an independent review without another person's approval. **A report
is not an observation**: the reviewer checks claims against the primary
source, whether that is a cited paper, a data file, a test log or a live
GitHub run.

For remote PRs, the existing authenticated human-approval route is an explicit
alternative when a reviewer model is unavailable. Follow
[supported human review](cross-vendor-review.md#supported-review-when-one-model-is-unavailable):
keep acceptance requirements, provide a decision brief and interactive support,
and preserve exact-tuple approval and all other merge checks. This is human
approval, not a claim of cross-runtime independence. It does not change Tier 0
review validation or grant ownership of another runtime's tasks. With two or
more people on the roster it is the only landing route, and its record is the
second person's formal review ([`people.md`](people.md#the-approval-record-and-the-directing-person)).

Work graduates between tiers by a handoff with citations, never by copying:
a study's synthesis is cited by the article section built on it; a hypothesis
stated in a text becomes an experiment handoff that cites the text; an
experiment result that is to be operated enters the production repository
through a task record and the Tier 3 route. When a study grows code worth
keeping, it is split out with history (`git subtree split`) into a repository
that starts in Tier 2.
