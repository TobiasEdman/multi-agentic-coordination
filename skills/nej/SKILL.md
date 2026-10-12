---
name: nej
description: Record, in one line, that the agent just did something wrong, as a typed correction record instead of prose. Use when the user says "/nej", "/wrong", or otherwise corrects the agent and wants it logged. Only records; never changes hooks, rules, or memory.
---

# Nej (`/wrong` is the English alias)

A correction is the human saying *the agent just did something wrong*. This
skill turns that into one typed JSONL record so corrections stop being prose
that has to be regex-mined later. It records and nothing else.

## Invocation

```
/nej [§N | N | unknown] [nit | wrong | costly] <what happened, one line>
```

Examples the user may type:

- `/nej §1 wrong edited the fetch code while I was only asking what it does`
- `/nej costly you lost the whole research pass, nothing was saved`
- `/nej det är fel, det var en fråga`
- `/wrong 3 touched running code`

Fill what the user left out. Rule defaults to `unknown` unless the mistake
clearly maps onto one of the twelve global rules (§1–§12 in
`~/.claude/CLAUDE.md`); pick the rule only when you are sure, otherwise leave
`unknown` rather than guess. Severity defaults to `wrong`: `nit` is a small
style or wording slip, `wrong` an incorrect action or claim that cost a turn or
two, `costly` lost work, a wrong edit to running code, or anything that cost
the user real time.

Then run the canonical command, regardless of runtime:

```bash
~/.agents/bin/agentic-continuity corrections add \
  --repo "$(git rev-parse --show-toplevel)" \
  --runtime "<actual-runtime>" \
  --session "<actual-session-id>" \
  --rule "<§N|unknown>" \
  --severity "<nit|wrong|costly>" \
  --what "<one-line summary of what the agent did wrong>" \
  --quote "<the user's own words, verbatim>"
```

For Claude the session id is `$CLAUDE_CODE_SESSION_ID`. Pass the user's words
verbatim in `--quote`; `--what` is your own one-line summary of the error.
`--turn <n>` is optional: when omitted, the command reads the turn counter
from this session's own liveness record under
`~/.agents/continuity/active-sessions/`, and for Claude derives the transcript
path when that file exists. Do not invent a turn number.

Report the returned path and the record on one line each, then continue with
whatever the user wants next. Do not apologise at length and do not change
behaviour mid-turn because of the record: the record is for later analysis,
and the user's correction itself tells you what to do now.

## What this skill must never do

- Change hook behaviour, `CLAUDE.md`, `AGENTS.md`, rules, or memory files.
- Write into the session inbox, the comms-protocol ledger, or a checkpoint.
- Record a correction the user did not make, or soften the user's words.
- Hand-write a timestamp. The command stamps real UTC itself.

## Read the records

```bash
~/.agents/bin/agentic-continuity corrections list --repo "$(git rev-parse --show-toplevel)"
~/.agents/bin/agentic-continuity corrections list --all --since 2026-10-01
~/.agents/bin/agentic-continuity corrections list --repo . --json
```

The table form prints one record per line with `what` last and untruncated.
`--json` returns `{"paths", "corrections", "malformed"}`; malformed lines are
counted and skipped, never raised, so one bad line cannot hide the rest.

## Storage

One append-only file per repository:
`~/.agents/continuity/corrections/<repository-key>.jsonl` (mode 0600, locked
append with fsync, never rewritten, never rotated). The repository key is the
same canonical Git identity the checkpoint and inbox stores use, so all
worktrees of one repository share one log.

## Record schema (`agentic-correction-v1`)

One JSON object per line, keys sorted, no additional properties.

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | `"1"` | Schema version of this record. |
| `kind` | `"agentic-correction-v1"` | Record type; lets a reader reject other JSONL. |
| `id` | string | `<epoch-ms>-<8 hex>`; unique per record. |
| `ts` | string | Real UTC, `YYYY-MM-DDTHH:MM:SSZ`, stamped by the command. |
| `runtime` | `claude` / `codex` / `mistral` / `human` | The runtime that was corrected. |
| `session` | string | Runtime-scoped hash of the session id, same form as checkpoints and inbox records, for joining. |
| `session_id` | string | The raw native session id, so the transcript can be located. |
| `repository_key` | string | Canonical repository identity (`<name>--<12 hex>`). |
| `rule` | `§1`…`§12` or `unknown` | Which global rule was broken, if known. Input accepts `1`, `§1`, `s1`, `rule-1`. |
| `severity` | `nit` / `wrong` / `costly` | How much it cost. |
| `what` | string, 1–500 chars, one line | The agent's one-line summary of what it did wrong; whitespace is collapsed. |
| `turn` | integer or null | User-turn index of the correction, if known. |
| `turn_source` | `explicit` / `active-session` / null | Where `turn` came from; null exactly when `turn` is null. |
| `transcript` | string or null, ≤4096 chars | Path to the session transcript when cheaply derivable; bytes kept exactly. |
| `quote` | string or null, ≤1000 chars | The user's own words, verbatim: bytes kept exactly, newlines included. |

Every record is validated against this schema before it is appended, and
again when listed. A correction with an unknown rule is still a correction:
labelling the rule later is cheaper than losing the event.

## Until the next release is installed

The installed launcher runs the release in `~/.agents/environments/`; a release
older than the one that added `corrections` rejects the subcommand. Until then
run the same command from a multi-agentic checkout that contains it:

```bash
PYTHONPATH=src <checkout>/.venv/bin/python -m agentic_task.continuity corrections add ...
```

The records land in the same shared store either way.
