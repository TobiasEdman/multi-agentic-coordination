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
   is not a request; a verdict on it could not be used by `integrate`.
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
   compared field by field with the reviewed tuple. The Coordinator App is
   private, so `prepare` takes the App's identity from the
   `performed_via_github_app` of this attempt's confirmed findings posts. Each
   post's comment is read once by its id, and that one read both confirms its
   body and gives its identity; a post confirmed through the listing after a
   lost POST response is read by id once too. The POST response's field, when
   the response names the same comment, is kept beside it. Every value must
   name the configured App and they must agree; an explicit null is refused
   by `prepare` as naming no usable identity. A post without an identity
   refuses the carrier, naming the lens and comment and saying whether its
   read failed, carried no `performed_via_github_app`, or was not made, as
   when the listing found another comment than the response named. For a
   failed read the journal keeps a cause on one line of at most 200
   characters: gh's own stderr without the command it echoes, as much as
   `comms_protocol._run` passes on (its first 200 characters, so a status gh
   printed after them is lost), or a fixed text when what
   `comms_protocol._run` passes on has no printable text; a timeout's bound;
   another error's type and message, whose end is kept too when it has more
   than one line; or which check the reply failed. The PR's comment listing,
   which can lag behind the posts, is not used for the identity. Before each
   post the dispatcher re-reads the PR and refuses when the head or base
   moved, when required checks are failed, or when the runtime identity,
   policy digest or declaration digest differ from the journalled run; it
   does so again right before the verdict.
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
agentic-task dispatch <repo> --owner <owner> --repo-name <repo> [--repo-id <id>] [--base <branch>] [--runtime claude|codex] [--dry-run] [--json]
```

`--repo-id` is needed to post; a dry run does not need it. `--base` names
the protected base branch and defaults to `main`.
`--dry-run` prints the exact command, worktree and journal path for each
request and starts nothing. Every run, dry or posting, checks `--owner`,
`--repo-name` and `--base` by the App transport's own rules, after the
`--runtime` check. A malformed one exits 2 with a plain
`dispatch refused: <reason>` line, ahead of the `--repo-id` and credential
checks and before any GitHub read.

Posting needs the Coordinator App environment
(`AGENTIC_GITHUB_APP_ID`, `AGENTIC_GITHUB_INSTALLATION_ID`,
`AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE`) in the dispatcher's own environment;
it is never passed to the child. A posting run checks all three before it
reads the queue. It exits 2 with one JSON report: unset or empty variables
are listed under `missing`, and ids that are set but invalid are listed
under `invalid` with the reason. The key file is only checked for presence;
a key file that is set but cannot be read is refused after that, still with
exit 2 and before the queue is read.

One invocation is one pass. To run it unattended, schedule it on the machine
that holds the subscriptions, for example with `launchd` every 15 minutes;
the journal and lock make overlapping invocations safe. A hosted scheduler is
out of scope.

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
