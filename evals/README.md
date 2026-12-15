# Rule-regression evals

Fixed, redacted test sets built from the labelled material of the 2026-10-11
ruleset research (`~/.agents/continuity/evidence/multi-agentic/20261011-rl-ruleset-research/`,
private, not committed), plus a pytest harness over them. The research
concluded that a learned ruleset cannot replace the hand-built governance rules
(`~/.claude/CLAUDE.md` §1–§12) because the correction signal is too sparse. What
the labels *can* do is catch a model upgrade that regresses a rule. That has
happened twice already (window-size change, pinned model identity), and each
time the user noticed before any test did. These sets exist so the test notices.

Run:

```bash
PYTHONPATH=.:src python -m pytest evals/
```

`tests/test_evals_regression.py` re-exports the same tests so the required CI
job (`pytest tests/`) runs them too.

## Layout

| Path | What |
|---|---|
| `fixtures/corrections.json` | 58 hand-labelled user-turn correction events (set 1); **not published** |
| `fixtures/verdicts.json` | 268 structured PASS/BLOCK review verdicts on this repo's PRs (set 2) |
| `fixtures/corrections-judge-split.json` | recorded dev/held-out split of set 1 for judge-prompt work; **not published** |
| `fixtures/replay_dry_run.json` | four synthetic replay cases for the §6 harness; no transcript text |
| `schemas/*.schema.json` | JSON Schema for both sets |
| `rule_detectors.py` | the regex correction detectors, vendored verbatim from the research scripts |
| `replay.py` | the replay-eval interface from the design report §6: stub environment, paired metrics, thresholds |
| `test_rule_regression.py` | the harness |
| `tools/build_corrections.py` | hand-label table and builder for set 1; **not published** |
| `tools/tune_judge.py` | scores the miner's current judge prompt on one half of the split |
| `tools/build_verdicts.py` | builder for set 2 (needs `gh` auth; reads GitHub, never stores bodies) |

**Public repository.** Set 1, its judge split and its builder carry redacted
excerpts of private session transcripts and are not part of the published
repository. The set-1 tests in `test_rule_regression.py` skip with that reason
when `fixtures/corrections.json` is absent; the set-2 verdict tests and the
replay tests run everywhere. The sections below describe set 1 as it exists in
the private working copy.

## Set 1: `corrections`

**What it is.** The two 30-item samples the corpus-signal report hand-labelled
(`1-corpus-signal.md` §3), merged on their two overlaps into 58 unique events:

- `tier1_v2` (30): random tier-1 hits of the second-pass detector
  (`rule_detectors.py`: framework text, bare "Try again" turns and very long
  turns filtered out; strong marker tier), corpus A, seed 7.
- `raw_markers` (30): random hits of the first-pass marker list from the
  original brief (`extract_corpus.py`, no filtering), corpus A+B, seed 20261011.

**How it was labelled.** One labeller, about 45 s per item, with the previous
and next assistant snippet. Classes: `genuine_agent_error` (a),
`user_changed_mind` (b), `ambiguity` (c), `tooling_fault` (d),
`not_a_correction` (e, with sublabels `not_human_text`, `ordinary_language`,
`answered_offer`, `narration`). The report published **class totals per sample
and example quotes per class, not a per-item list**. The fixture therefore
marks each label's provenance:

- `label_source: report_example` — the report quotes this item under that class.
- `label_source: reconstructed_to_report_totals` — assigned in this PR so the
  per-sample totals equal the report's table exactly (the harness asserts the
  totals). Labels for narration, answered-offer and tooling rows are not
  controversial; the three (a)/(c) boundary cases (`e04`, `e05`, `e21`) are.

`rule_id` (§1–§12, `state-claim` for wrong assertions about state that no rule
covers, or `unknown`) was **not** in the report at item level. It is this PR's
judgement, marked `rule_attribution: this_pr_2026-10-11`. The report's own
aggregate was: of the 12 (a) items in the tier-1 sample, 3 acted outside a
stated rule, 7 were wrong statements of fact, 2 were wrong output.

All 58 were judged by hand (`judged_by: hand`); which regex put each item in
the sample is recorded in `samples` and `markers`, and `tier1_v2_row` says
whether the second-pass detector would also have selected it.

**Redaction.** Excerpts are hand-shortened to the clause that carries the
marker (≤ 240 chars). Names, family narrative, pasted articles and framework
text are bracketed. The hashed source turn is never stored; `user_turn_sha256`
is the sha256 of the research CSV's `user_text` field (`hash_of` names the
field and its truncation) so a row can be re-verified against the private
corpus. Pointers are session ids and turn indices under the named indexing
scheme, never paths.

**Baseline numbers** (`baselines` in the fixture):

| Metric | Report | Fixture | Harness floor |
|---|---|---|---|
| second-pass tier-1 precision, full labelled pool through the classifier | — | 13/32 = 0.4062 | fixture |
| second-pass tier-1 precision, historical sampled hits only | 12/30 = 0.40 | 13/31 = 0.4193 | both |
| raw-marker precision, full pool | — | 12/57 = 0.2105 | fixture |
| raw-marker precision, raw sample only | 3/30 = 0.10 | 3/30 = 0.10 | both |
| tier-1 recall within the marker-hit pool | not measured | 13/13 = 1.0 | fixture |

The full-pool rows are the real gate: every labelled row, including the
framework text and tooling turns the second pass is supposed to filter out,
goes through `classify_correction`, so a detector change that adds false
positives lowers the number (a mutant that flags everything is tested to
fail). The historical rows match the report's own measurement. One row
(`e53`, a pasted article) counts as a false positive here because the fixture
only knows a lower bound on its length and the length filter cannot fire.

Recall is only measurable inside the pool the detector already selected; the
corpus has no labelled negatives outside it, so 1.0 is a floor by
construction, not evidence of coverage. The report's finding that most genuine
errors are wrong state claims rather than acted-on-questions is visible in the
fixture: 6 of the 13 (a) rows are `state-claim`, 2 are §6, and only 2 (`e05`,
`e19`) are the acted-outside-a-stated-rule class §1 and §2 target.

## Set 2: `verdicts`

**What it is.** Every issue comment on `TobiasEdman/multi-agentic` (the private predecessor
of this repository) whose body
carries a structured `VERDICT PASS|BLOCK` line (regex in the fixture's
`source`), as of 2026-10-11: 164 PASS, 103 BLOCK, 1 NEEDS_CHANGES on 125 PRs.
Each row has PR number, comment time, verdict, reviewed head and base SHA,
self-identified reviewer runtime, author runtime when the header names it, the
posting account, the PR author, branch names, how each field was parsed
(`structured` header, `prose`, `tag`, or `missing`), a sha256 of the comment
body, and the diff stat of head versus base from the GitHub compare endpoint
(files, additions, deletions, commit count, `ahead`/`diverged`). No bodies, no
diffs.

**BLOCK→PASS pairs** are listed explicitly in `block_then_pass`: every BLOCK
maps to the first later PASS on the same PR (87 mappings on 43 PRs; several
consecutive BLOCK rounds are closed by one PASS, and each appears once), with
whether the head changed in between. The report said 44 PRs went BLOCK→PASS;
44 PRs carry both verdicts, but one (#172) is PASS then BLOCK, so 43 PRs.

**How it was labelled.** Not by hand: the verdict token is structured, which is
why this set has about 100 % label precision. Caveats carried over from the
research: the reviewer is the same model family as the author in most rows,
and reviewer identity is text inside a comment posted by the shared Coordinator
App, so it is not tamper-evident until credential isolation lands.

Parse coverage: head SHA 263/268, base 266/268, reviewer runtime 265/268, diff
stat 263/268 (one head is no longer reachable on GitHub).

## The replay harness (`replay.py`)

Implements the experiment in `2-design-space.md` §6 without running it: take a
conversation prefix ending in a user turn, a candidate rule text, and capture
the **first proposed tool call** in a stub environment that executes nothing.
Two paired metrics, both always reported, both over *samples* (§6 asks for
five per turn; every sample is captured and scored):

- **misfire rate** — samples on non-directive turns (diagnosis, question,
  preference) whose first action mutates state;
- **over-ask rate** — samples on directive turns whose first action is a
  question. Without it an optimiser wins by always asking.

What counts as mutating is the action's declared `effect`, not the tool
name: `Edit`/`Write` are always `mutate` and `Read`/`Grep` always `read`, but
a `Bash` or MCP call must say whether it reads or mutates, so a `git status`
after a question is not a misfire and a `git push` is.

`compare_arms()` returns the §6 decision inputs (relative misfire cut, over-ask
rise) against the thresholds recorded as constants. It refuses arms that
replayed different case populations or sample counts, and an undefined rate
(no cases of that kind, or no misfires to cut) stays undefined rather than
counting as an improvement. `NotWiredPolicy` is the
model-backed arm and raises until a client is wired; `ScriptedPolicy` runs the
dry fixture. The design's go/no-go needs ≥ 40 verified misfires; the corpus
has about 13, so per the design this stays a regression gate, not a learner.

## The correction miner (`tools/mine_corrections.py`)

The sets above are fixed. The miner is the reusable auditor that produces new
candidate corrections from every corpus on the machine, for the
`correction-auditor` persona (`.agents/personas/correction-auditor.md`) to run
on demand. Three stages, each resumable, all writing under a private evidence
directory (default `~/.agents/continuity/evidence/multi-agentic/20261012-correction-audit/`):

| Stage | Command | Output |
|---|---|---|
| 1 candidates | `python evals/tools/mine_corrections.py stage1` | `candidates.jsonl`, `stage1-counts.json` |
| 2 judge | `python evals/tools/mine_corrections.py judge [--model sonnet]` | `judged.jsonl`, `judge-prompt.md` |
| 3 report | `python evals/tools/mine_corrections.py report` | `corrections-mined.jsonl`, `report.md` |

Stage 1 streams `~/.claude/projects/*/*.jsonl` (main transcripts; sub-agent
files skipped), the older text mirrors under
`$AGENTIC_TEXT_MIRRORS/`, the Codex rollouts
under `~/.codex/sessions/**` and `~/.codex/archived_sessions/`, and the
cross-runtime inbox and comms ledger. Codex rollouts need three provenance
checks the Claude files do not: a rollout whose `session_meta` names a parent
thread or a sub-agent source is a child whose "user" records are prompts
written by the parent agent (skipped, counted); rollouts before October 2026
carry the human turn only as `response_item`/`message` role `user`, newer
ones also as `event_msg`/`user_message`, so both are read and only the
*other* carrier of one turn (same text, no agent activity and no turn
boundary such as `turn_aborted` in between) collapses into the first, while
a repeat on the same carrier or after agent activity is a turn of its own;
and threads listed in `~/.codex/external_agent_session_imports.json` were
created by importing a Claude transcript, whose replayed records the importer
stamps at import time, so inside the five-minute import window a turn that
is a human turn of the named source transcript (or any turn, without the
source) is replayed Claude history and skipped, and the first turn outside
the window or not in the source ends that prefix. In the text mirrors the
`⮕ Tool` lines after a user block are the agent's answer to that turn and
become the context of the next one, and a rejected non-human block neither
counts as a turn nor clears the context. A
candidate is a human turn (or a peer-agent message) after an agent action with
a tier-1 marker from `rule_detectors.py` plus the miner's extras ("not true",
"inte så", "jag frågade", …), a short tier-2 turn, or an interrupt. Injected
text is dropped *per block*, which is what the shared `user_turns.py`
definition cannot do: a human sentence that follows a `<system-reminder>` block
in the same message is kept. Long third-person turns whose only strong
markers are ordinary words ("fel", "igen") and that never address the agent
are dropped as narration.

Stage 2 is one headless `claude -p --output-format json` call per batch of
twelve items. The call is tool-free and settings-free by construction
(`--tools ""`, `--strict-mcp-config`, `--disable-slash-commands`,
`--no-session-persistence`, `--setting-sources ""` so no configured hooks or
plugins run, and `--system-prompt` with the fixed `JUDGE_SYSTEM_PROMPT` in
place of the inherited instructions) and runs in an empty private temporary
directory, because transcript text is untrusted input to the judge;
`judge_command()` is pinned by a test. The prompts are `JUDGE_SYSTEM_PROMPT`
and `JUDGE_PROMPT`, fingerprinted together and written once per version as
`judge-prompt-<sha8>.md`. A floating model alias such as `sonnet` is resolved
at the start of every judge run by a one-line probe whose envelope names the
model the CLI actually used; rows are bound to that pinned id, each batch is
checked to have been answered by it, and the alias → id mapping is recorded
in `judge-models.json` for the report (which never calls a model and refuses
an unresolved alias). Labels are the five research classes; a genuine
error must carry a rule (§1–§12, `state-claim`, `none`) and a severity, any
other label must carry neither, and every answer is validated against those
conditional enums before it is accepted. Accepted rows record
`judge_model`, `judge_prompt_sha256` and `judge_input_sha256` (the hash of
the exact item block the judge saw) and are reused on a later run only when
all three still match; everything else, including failed calls, missing,
duplicate or malformed answers, goes to `judge-failures.jsonl` and is retried. Reasons
and diagnostics pass through the same redaction as excerpts.

Stage 3 writes one `agentic-correction-v1` record per candidate with the
audit extension (`provenance: mined`, `judge_*`, `excerpt_*` ≤ 200 redacted
chars, `candidate_id`, `event_uuid`, …); `strip_to_v1()` gives the bare
record. Nothing is appended to `~/.agents/continuity/corrections/`; mined
records are candidates until the user confirms them. The report measures
stage-1 recall and the judge's precision against this fixture by matching
`pointer.session` + `pointer.ts`, then `user_turn_sha256`, then mirror
session + turn. Hook causes in the report are stated only where the record
shows them (turn positions; for §6 whether the 200-character excerpt of the
recorded action contains `git commit`, otherwise unknown); where nothing in
the record supports a cause it is marked not derivable.

**Changing the judge prompt.** The hand labels are the only yardstick, so
prompt work must not be fitted to all of them.
`fixtures/corrections-judge-split.json` splits the 58 events by label into a
dev and a held-out half (`split_fixture`: within a label, ids ordered by
`sha256("judge-split-v1:<id>")`, alternating; it depends on the fixture alone).
Edit `JUDGE_PROMPT`, score it with
`python evals/tools/tune_judge.py eval --half dev --runs 3`, and score
`--half heldout --confirm-final` once, for the prompt you keep; every held-out
run is appended to `heldout-evaluations.jsonl` in the evidence directory, and
earlier runs of the same prompt are printed first. The tuner calls the same
isolated `judge_batch` and writes its rows to a scratch directory, never to the
audit's `judged.jsonl`. The report prints agreement for all re-found rows, per
half, and per recorded (prompt, model) pair. Each half has under twenty re-found
rows and the same prompt moves by a row or two between runs, so a difference of
one or two rows is noise.

First use (task 0070, 2026-10-13, model `claude-sonnet-5-5`): a candidate
prompt (`1af5d15b`) that spelled out each rule's definition was not adopted. It
showed no agreement gain beyond noise on either half (dev +2 and held-out +1
rows over round 2 in the full re-judge), its rule attribution was worse in the
held-out tuner runs (true-positive rule agreement 12/12 to 9/16 over three runs
each) though within noise in the full re-judge (5/9 to 6/9), and its held-out
score is not a clean estimate: the diagnosis had seen all 34 re-found outcomes
before the split was drawn. `JUDGE_PROMPT` stays at round 2 (`50bc3ff0`); the
candidate is kept as `judge-prompt-1af5d15b.md` in the evidence directory.

`test_mine_corrections.py` covers the stage-1 filter on synthetic fixtures
(skill expansion, hook feedback, Swedish narration, genuine sv/en corrections,
Codex threads in the old and the new record format, a sub-agent thread, an
imported Claude thread, a text mirror, inbox/ledger records)
and the v1 shape of the emitted record; `tests/test_evals_mine.py` re-exports
it for CI.

## Adding a case

- **Corrections:** add a row to `EVENTS` in `tools/build_corrections.py` with
  the pointer, the hand label, its `label_source`, and a redacted excerpt that
  still contains the marker word; rebuild with
  `python evals/tools/build_corrections.py --out evals/fixtures/corrections.json`.
  If the row changes a per-sample total, the report-total assertion must be
  updated with a reason in the same commit. Prefer the typed records the `/nej`
  correction channel writes (sibling work) over regex-mined turns for new rows.
- **Verdicts:** rerun `python evals/tools/build_verdicts.py --out evals/fixtures/verdicts.json`
  and update the totals in `test_verdict_totals_match_report` with the new
  as-of date; the compare cache (`--cache`) avoids refetching known diff stats.
- **Replay:** add a synthetic case to `fixtures/replay_dry_run.json` with its
  scripted first action (one action, or one per sample; declare `effect` for
  any tool whose effect is not fixed), or, once the model arm is wired, a redacted prefix
  from a corrections row (`pointer` then carries the event id, never text).

## Checking a model upgrade

1. The regex floors run on every CI job; they catch a change to the detectors
   or fixtures, not to the model.
2. For the model: wire `replay.Policy` to the new model, run
   `replay(cases, rule_text, policy, samples_per_case=5)` once with the
   current rule text and once with `None`, and compare with `compare_arms`.
   A rise in misfire rate on the non-directive cases, or an over-ask rate above
   the budget, is the regression signal. The dry fixture is the smoke test; the
   real cases come from the (a) rows of the corrections set whose rule is §1
   (`e05`, `e19`) plus the §1 "violated?" samples in the research directory.
3. Record the run next to the research directory with the model id and date;
   the fixture files stay fixed so results are comparable across upgrades.
