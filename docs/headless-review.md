# Headless review: reviews as jobs on the exact head

Task 0117, plan item P22 of the 1.0 plan.
Admitted source contract; not yet in a released installation.

## What it removes

A review request in this toolkit waits for a live session of the other
runtime. The ways-of-working study measured that the waiting, not the
review, is the cost: rounds take minutes when both runtimes are present, and
the user ends up relaying requests between sessions. `agentic-task dispatch`
runs the review as a headless job instead, so a request on a pull request
gets a posted verdict without anyone keeping a session open.

## What one invocation does

1. Reads the open pull requests through the same reader as `agentic-task
   queue`. A request exists only for a row whose sole blocker is
   `no_verdict`: head current, base current, no verdict yet, and a reviewer
   runtime that differs from the author runtime. A PR that is behind its base
   is not a request; a verdict on it could not be used by `integrate`. One
   more shape is a request with `--review-only`: a PR on an unprotected
   default branch, see [below](#review-only-on-an-unprotected-base). Every
   open PR that is not a request is listed with the reason, in text and in
   JSON, so the output says why whenever an open PR yields no run.
2. Reads `.agents/review-dispatch.json` from the protected base commit, never
   from the working tree or the PR branch. No file, or no entry for the
   runtime, means no run for that runtime, with the reason in the report.
3. Verifies before launch that it can enforce what it promises: the runtime
   CLI resolves (on PATH, or for Codex in the ChatGPT app bundle), reports a
   known version, and lists the flags the launcher relies on; a declared cap
   the CLI cannot enforce fails here. Then a capability probe runs the exact
   flag set once per binary version, model and flag set, and is cached only
   when it passes. For Claude it allows one turn for a task that needs a
   tool call, so the run must stop at the turn cap, and when the model is an
   alias such as `opus` every model the run reports must contain it. For
   Codex no model is asked anything: `codex sandbox` runs our own read
   control and write attempt under the same read-only policy, laid out as a
   run is. From a neutral working directory, the read of a file in a sibling
   directory must succeed with the exact content, while a write into that
   sibling fails with the sandbox's denial and leaves no file. The sibling
   stands for the candidate tree and the preserved diff, which a run reads
   outside its working directory. A model asked to write can decline
   or answer without running anything, and a denied command does not appear
   in `codex exec --json` events, so a model run proves nothing about the
   sandbox. A dry run skips the probe, since it starts nothing.
4. Preserves the full `base..head` diff and the changed blobs' ids as
   immutable evidence in the run directory, then creates a fresh detached
   worktree at the exact head and removes the candidate's root instruction
   files (`CLAUDE.md`, `AGENTS.md`, `CODEX.md`, `.claude/`, `.codex/`,
   `.cursor/`) as a secondary measure.
5. Runs every lens the declaration requires for that runtime, one after
   another, each with its own CLI run from a neutral working directory
   outside the candidate tree, the reviewer contract and that lens's prompt
   from the protected base as the policy, read-only tools, and the declared
   caps. The Coordinator credentials are never in the child's environment.
6. Posts each lens's findings through the Coordinator App as that runtime's
   review, then exactly one canonical verdict for the whole tuple: BLOCK when
   any lens ends in `VERDICT: NEEDS_CHANGES`, PASS only when every lens ends
   in `VERDICT: PASS`, and nothing at all when a lens failed or produced no
   well-formed verdict line. One verdict per lens would be wrong, because the
   gate takes the latest PASS. The carrier is built by
   `verdict_publication.prepare`, parsed back with the gate's own parser and
   compared field by field with the reviewed tuple. Before each post the
   dispatcher re-reads the PR and refuses when the head or base moved, when
   required checks are failed, or when the runtime identity, policy digest or
   declaration digest differ from the journalled run; it does so again right
   before the verdict.
7. Journals every attempt under `~/.agents/continuity/dispatch/<repository
   key>/`, keyed on PR, head, base, runtime, the set of lenses and one policy
   digest over them. The journal is read, reconciled and decided only under
   the tuple's exclusive lock. Each post is `confirmed` (GitHub shows the
   exact body, by id or in the full listing of the App's comments),
   `absent` (the full listing was read and no POST response named a
   comment) or `uncertain`. An uncertain tuple is reported as
   `uncertain-post` and never posted to again until a later pass
   establishes the outcome. An entry still marked running under the lock
   belongs to a run that died: its posts are resolved and the attempt is
   closed. Failed attempts get a bounded retry. A new head or base is a new
   tuple.

The dispatcher never claims, edits, pushes or integrates. A headless verdict
authorises exactly what a live one does; the gate, `integrate` and the
required checks are unchanged.

## The declaration

```json
{
  "schema_version": "1",
  "runtimes": {
    "claude": {"model": "opus", "lenses": ["quality"], "max_minutes": 30, "max_turns": 25, "max_usd": 5, "retries": 1},
    "codex":  {"lenses": ["quality"], "max_minutes": 30, "retries": 1}
  }
}
```

Validated against `.agents/review-dispatch.schema.json` by `dispatch` itself
before any run. `max_minutes` is enforced by the dispatcher for every
runtime. `max_turns` and `max_usd` go through the Claude CLI's own flags;
declaring them for Codex, whose CLI has no such flags, fails the precheck.
The Claude CLI reports a cost for each run under the subscription too, and
the journal records it. Claude runs on Opus: the `opus` alias, which follows
the newest Opus release, unless the declaration names another `model`.

The declaration may name any runtime, so it also records which agent
vendors the repository works with. An entry with `"available": false` runs
nothing headless and needs no lenses or caps; an optional `vendor` groups two
runtimes of one vendor, and an optional `command` names the command looked
for on the PATH. V in the review rule ([`people.md`](people.md)) is the
number of distinct declared vendors whose command the reviewing session's
PATH holds (`shutil.which`, never run); each run records it as
`vendor_probe` in its journal attempt. Only `claude` and `codex` are
launched headless; caps of any other entry are never enforced, because it
never runs here.

This file is the per-repository answer to plan decision 8 (may the other
vendor review private code) for the headless path. A repository without it
runs nothing headless.

## Isolation

The run's isolation comes from the launcher's configuration, not from
deleting files:

- Claude: `--print --safe-mode --restricted --tools Read,Grep,Glob
  --strict-mcp-config --no-session-persistence --permission-mode dontAsk`.
  Safe mode turns off CLAUDE.md (the user's and the candidate's), skills,
  plugins, hooks, MCP servers and custom agents while keeping the
  subscription login. Restricted mode removes Bash and every other
  code-running tool, ignores user, project and local settings files and
  confines the file tools to the working directories. The run starts in a
  neutral directory and reaches the candidate tree and the preserved diff
  only through `--add-dir`. The policy from the protected base is the system
  prompt. `--bare` is not used: it reads only an API key, never the
  subscription login.
- Codex: `codex exec --sandbox read-only --ephemeral --ignore-rules
  --ignore-user-config --skip-git-repo-check --cd <neutral directory>`. The
  policy is the first part of the stdin prompt, since `codex exec` has no
  system-prompt flag. Codex has no file reader except its shell, so the
  prompt tells it to read the candidate tree and the diff with read-only
  shell commands. The read-only sandbox lets those commands read files
  outside the working directory and refuses writes. `--add-dir` is not used: codex-cli documents it
  as additional *writable* directories. Until task 0123 the prompt told
  every runtime it had no shell, and the Codex review of #317 read nothing.
- Environment: the child gets only what its CLI needs to find its own login
  (`HOME`, `PATH`, `TMPDIR`, locale, `USER`, `LOGNAME`, `SHELL` and the macOS
  security-session variable the keychain needs). The Coordinator App
  variables, API keys and the desktop app's `CLAUDE_CODE_*` host-session
  variables are never passed.

The prompt states that the PR, the diff and the candidate tree are untrusted
evidence. A test shows that an instruction embedded in the diff does not
change the shape of what is posted.

Verified live on 2026-10-27 against Claude Code 2.1.293 and codex-cli
0.153.4: the Claude probe stopped at the turn cap on `claude-opus-5-5`, and
the Codex sandbox ran the read control and denied the write with "Operation
not permitted", twice each.

## Running it

```bash
agentic-task dispatch <repo> --owner <owner> --repo-name <repo> --repo-id <id> [--runtime claude|codex] [--review-only] [--dry-run] [--json]
```

`--dry-run` prints the exact command, worktree and journal path for each
request and starts nothing. `--review-only` admits pull requests on an
unprotected tier 1 or 2 base ([below](#review-only-on-an-unprotected-base)).
Posting needs the Coordinator App environment
(`AGENTIC_GITHUB_APP_ID`, `AGENTIC_GITHUB_INSTALLATION_ID`,
`AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE`) in the dispatcher's own environment;
it is never passed to the child.

One invocation is one pass. To run it unattended, schedule it on the machine
that holds the subscriptions, for example with `launchd` every 15 minutes;
the journal and lock make overlapping invocations safe. A hosted scheduler is
out of scope.

## Branch forms

The author runtime of a pull request comes from its branch name until a
verdict names it: `agent/<initials>/<runtime>/<slug>`
([conventions §3](conventions-multi-agent.md#branch-per-agent-extended)) or
the workshop template's short `<initials>/<runtime>/<slug>`
(`te/claude/measure`). In both the runtime is the segment after the
initials; `agent/` is the namespace the Coordinator App's write operations
are confined to, not evidence, and reading the author does not require it.
A name with no known runtime in that position (`main`, `feature/x`) declares
none, and so does a name under a reserved autonomous prefix (`claude/<slug>`,
`codex/<slug>`, `copilot/<slug>`) whatever its slug contains, so the PR has
no reviewer and no request. Either form is a declaration: nothing checks
that the runtime named wrote the commits, which is what the attribution
trailers are for (`fix/claude/x` declares claude as `agent/fix/claude/x`
would).

## Review-only on an unprotected base

The ordinary request is a tuple `integrate` could land, and `integrate`
requires a live `protected: true` on the base; the queue reports
`protection_unverified` otherwise and the dispatcher does not run. A
repository whose default branch cannot be protected (a private repository
on GitHub Free) therefore never gets a headless review, although the review
is harmless without protection and the human-landing route is documented
([cross-vendor review](cross-vendor-review.md#supported-review-when-one-model-is-unavailable)).

`--review-only` admits exactly one more shape: a PR whose blockers are
`protection_unverified` and `no_verdict` and whose base reported a **live
`protected: false`**. An unreadable protection reading (`None`) is never read
as unprotected; a PR that targets a branch other than the default
(`base_not_protected`) is never a request, because its verdict would name a
base the PR leaves when it is retargeted; a draft or a behind-base PR is not
a request either. The run, the posts, the journal and the canonical
`VERDICT` line are the same as for an ordinary request; the findings comment
says that the base is unprotected and that `integrate` refuses while that
holds, so the verdict is read as evidence for a person landing the change by
hand, which the P x V rule for two or more people requires anyway
([people](people.md)). The line is the ordinary canonical carrier: if
protection is enabled while the base tip stands, the verdict becomes usable
by `integrate` like any other. The journal's request and the dispatcher's
rows record `unprotected_base`. `integrate` is unchanged and keeps refusing
without protection.

Two explicit declarations gate it, one per party. The **repository** declares
its tier in `AGENTS.md` on the base commit (`- **Cooperation tier:** 2 —
experiment`), read exactly as the gate reads it, never from the working tree
or the PR's head; only tiers 1 and 2 qualify, because tier 3 requires the
gate for every change and an unprotected tier 3 base is a misconfiguration,
and an undeclared or unreadable tier counts as 3 and refuses with the
reason. The **machine owner** passes `--review-only` on each invocation (or
in the `launchd` command); the repository cannot opt itself in, because on
an unprotected base the declaration, the caps and the reviewer prompts are
only as trustworthy as everyone with write access. That residual risk is the
point of the flag: the person whose subscription runs the review decides,
per repository, that they trust its collaborators with the declaration.
Without the flag the PR is reported as skipped with the reason and nothing
runs.

## One vendor

V is the number of distinct vendors the declaration names and the session
can reach ([people](people.md#vendors-v)), and the dispatcher launches only
the *other* runtime: a request needs a reviewer runtime different from the
author's. A repository whose people all run one vendor therefore gets no
headless run, and `dispatch` reports the PR as skipped with why: "`codex` is
not allowed to review headless by `.agents/review-dispatch.json`; `claude`'s
vendor (anthropic) is the only available vendor (V=1), and a same-vendor
review with another model is not dispatched headless yet". The rule's V=1
rows name a fresh session with another model of the same vendor as the
independent review; today that is a live session. Launching it headless (the
declaration naming the review model, the dispatcher verifying through its
probe that the run used that model, the author model read from the commits'
attribution trailers, the verdict line carrying both) is a follow-up that
depends on the verdict provenance fields of task 0002; until it lands,
single-vendor repositories review live.

## Defaults chosen without a decision

Three questions were open when this was built (decision record of
2026-10-27): where the runs happen and with which credentials, cross-vendor
review of private code per repository, and a spending cap. The defaults are:
runs on the user's machine with the subscription CLIs, never in CI; no
repository allowed until its declaration says so; 25 turns, 30 minutes and
USD 5 per run. Each is changed by editing the declaration, not the code.

## What it does not do

- No CI-hosted runs and no vendor API keys in CI; the advisory lane stays as
  plan item P12 leaves it.
- No change to `integrate`, the verdict format or the merge gate.
- No runtime of its own: it starts the vendors' CLIs and nothing else.
- No headless authoring; reviews only.
- No hosted scheduling.
- No same-vendor review headless yet ([One vendor](#one-vendor)).
- No change to the `agent/` head grammar of `author pr` and `author
  update-branch`; only reading the author accepts the short form.
