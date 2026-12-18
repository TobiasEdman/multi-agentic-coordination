# People: the roster and the review rule

A repository can be worked on by more than one person, each with their own
agents. Who counts as an independent reviewer, and whose approval lands a
change, then depends on how many people and agent vendors the repository
has. This page describes the roster that records the people, the rule that
uses it, and how two people work together under it. It implements phase 1
of the human collaboration plan (plan section 3, decisions HC-D4, HC-D10,
HC-D13 and HC-D15).

## The roster: `.agents/people.json`

```json
{
  "schema_version": "1",
  "people": [
    { "login": "TobiasEdman", "role": "owner", "binding": "confirm" },
    { "login": "highlunder", "role": "member", "binding": "confirm", "fallback": "TobiasEdman" }
  ]
}
```

| Field | Meaning |
|---|---|
| `login` | The person's GitHub login. Logins compare ignoring case, as GitHub resolves them, so one account can never count as two people. |
| `role` | `owner` answers for the repository and its roster; `member` reviews and approves like anyone on the roster. At least one owner. |
| `binding` | How the person is bound as the one who directed a pull request (HC-D15). `confirm` is supported; `claim` is reserved for phase 2 and binds no one yet. |
| `fallback` | Optional: another person on the roster who stands in when this one is away. Informational; it grants no approval. |

The gate reads the roster **from the protected base only**: the base the
verdict was reviewed against, and the live base when that moved. A pull
request that edits the roster is judged by the roster it started from, so
it cannot add its own approver. Adding or removing a person is an ordinary
reviewed change to this file.

The gate parses the file with its own strict parser (in `comms_protocol.py`,
which also runs as a standalone hook payload). `.agents/people.schema.json`
documents the same shape and `agentic-task doctor` checks the checkout's copy
against both. Without the file, the repository has the single owner it had
before (`TobiasEdman`), and nothing changes.

The people on the roster are the trusted people: their own logins carry a
person's authority for human approvals, grants and their revocations, human
acknowledgements and human `GATE` lines. Each of them may also object with a
`BLOCK`; a roster can add objectors but never removes one. A human `GATE`
hold belongs to the person who set it: only that person can clear it, and
nobody stands in for them, the owner included. The owner's holds count even
if a roster leaves the owner out.

## Vendors: V

V is the number of distinct agent vendors available to review in the
reviewing session. The vendors are declared in `.agents/review-dispatch.json`
on the protected base, which accepts any runtime id. Availability is checked
for each session rather than set once: a declared vendor counts when its
command (the entry's `command`, or the runtime id) is present on the
session's PATH, checked with `shutil.which` only; no vendor CLI is ever run
for this. An entry that says `"available": false` never counts (it then
needs no lenses or caps and runs nothing headless). An entry may name its
`vendor` when two runtimes share one; claude, codex and mistral default to
anthropic, openai and mistral. Each headless dispatch run records what it
saw in its journal (`vendor_probe`: per runtime `on-path`, `not-on-path`,
`declared-unavailable` or `invalid-command`, the vendors and V). Only claude
and codex are launched headless; any other entry declares a vendor that
reviews through live sessions.

V counts vendors, not models, by design. Vendor independence is an
authorization input: a model is a label the reviewing session declares about
itself, and nothing in a verdict authenticates it, so a count of models would
be a count of claims. The rule's V=1 rows still name "a fresh session with
another model" as the independent review; that is the working convention for
a single-vendor repository, and it is a live session today. The headless
dispatcher launches only the other runtime, so a single-vendor repository
gets no headless run, and `agentic-task dispatch` reports each pull request
as skipped with why
([headless review, One vendor](headless-review.md#one-vendor)).

## The rule

| Setup | A review counts when it comes from | The approval that lands a change |
|---|---|---|
| P=1, V=1 | a fresh session with another model | the one person (today's route) |
| P=1, V≥2 | another vendor's agent | the one person |
| P≥2, V=1 | another person's agent, or a fresh session with another model | a person other than the one who directed the writing agent |
| P≥2, V≥2 | another person or another vendor | a person other than the one who directed the writing agent |

P is the number of people on the protected base roster: the larger of the
roster on the base the verdict was reviewed against and the roster on the
live base the change would land on (no roster counts as one person for the
rule). So a verdict reviewed while the roster had one person does not land
under the one-person rule once a second person is on the roster. There is no
cool-off period.

- **One person.** Exactly the rule from before the roster: a canonical PASS
  from another runtime, integrated by that reviewer runtime, or the owner's
  comment approval integrated by the author runtime. The "fresh session with
  another model" row stays a working convention, as before.
- **Two or more people.** An agent's review never lands a change (except
  the T2 documentation relief below). The
  landing approval is a formal GitHub review from a person on the roster
  other than the one who directed the writing agent. That person's review is
  also the independent review the table asks for. Agent reviews still count
  as reviews and may still block, but they do not land anything.
- **Tiers.** The tier is the one the repository declares in `AGENTS.md`
  (`**Cooperation tier:** <n>`) on the protected base, both the reviewed and
  the live base, never the pull request's copy; an undeclared or ambiguous
  tier counts as T3, and so do two bases that declare different tiers. At
  T3 with one person the most independent review the setup allows is the
  row itself; at T3 with two or more people another
  person's approval is needed for every change, docs-only changes included.
  At T2 with two or more people a change that touches documentation only
  lands on an independent review, a cross-runtime agent PASS, without
  another person's approval; a person's request for changes still blocks it.
  Documentation is an allow-list, applied to every changed path (both
  sides of a rename): a `.md`, `.markdown`, `.rst` or `.adoc` file, or an
  image (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`) under `docs/`. No `.txt`
  file counts anywhere: `requirements.txt` and `constraints.txt` are what
  docs builds install from. No path segment may start with a dot, so nothing under `.claude/`,
  `.github/`, `.agents/`, `.cursor/` or any other dot-directory counts; no
  agent instruction or ownership file counts, at any depth (`AGENTS.md`,
  `AGENTS.override.md`, `AGENT.md`, `CLAUDE.md`, `CLAUDE.local.md`,
  `CODEX.md`, `GEMINI.md`, `MISTRAL.md`, `QWEN.md`, `WARP.md`, `CRUSH.md`,
  `CONVENTIONS.md`, `JULES.md`, `OPENCODE.md`, `copilot-instructions.md`,
  `SKILL.md`, `CODEOWNERS`, and any `*.local.md`, `*.instructions.md`,
  `*.prompt.md`, `*.chatmode.md` or `*.agent.md`); nothing in a directory
  named `src`, `test`, `tests`, `templates`, `skills`, `scripts`, `tools`,
  `hooks`, `deploy`, `deployment`, `schemas`, `migrations`, `evals`,
  `commands`, `agents`, `prompts`, `rules`, `instructions` or `plugins`, at
  any depth, counts, nor anything under `docs/governance/` at any depth; and no
  executable or configuration file counts, under `docs/` included
  (`docs/conf.py`, `docs/_config.yml`, `docs/index.html`). Other tiers get
  no relief.

The service-side engine (`approval.ApprovalEngine`) applies the review
column on top of its structural checks when it is given the rule
(`people_rule`, read with `people.load_people_rule`) and the person behind
each agent principal (`people_of`).

## The approval record and the directing person

With two or more people:

1. **The directing person confirms** the pull request's current head as
   theirs, from their own login, as a pull-request comment whose only line is

   ```
   CONFIRM <owner>/<repo>#<number> head=<full head SHA> directed-by=<their login>
   ```

   The confirmation covers that head only: after a new push the directing
   person confirms again, so nobody can approve commits they pushed under
   someone else's confirmation. It must come before review of that head
   starts (before the first formal review of the head by a person on the
   roster, and before any VERDICT for the head from a reviewer runtime, the
   Coordinator App or a person on the roster) and must not be edited. A review cannot
   carry the confirmation: GitHub's REST API shows no edit time for a review
   body, so a confirmation added to an old review could not be told from one
   made in time. A confirmation that names another person or another pull
   request refuses the landing. If two people confirm, or none does, no one
   is bound and nothing lands.
2. **Another person approves** with a formal review on the exact head:
   state *Approve*, submitted from their own account (not an App), whose
   body is only the canonical line

   ```
   VERDICT PASS <owner>/<repo>#<number> head=<sha> baseRefName=<branch> base=<sha> reviewer=human author=<runtime>
   ```

3. **The author runtime integrates** with
   `agentic-task integrate --human-approval <review URL>`. The gate checks
   the review, the confirmation, the roster on the base and every other
   merge check as before.

A `Requested-by:` trailer never binds anyone. When a commit in the pull
request carries one, it must name the directing person's login and no other
roster person; a trailer that names someone else, or no one on the roster,
refuses the landing. Branch prefixes are initials and claim records name
agents, so neither binds a person.

New refusals, each with a next step in the gate's message:
`landing-approval` (no qualifying approval, or an agent's PASS),
`review-objection` (a person on the roster requests changes, or the cited
approval is not the approver's latest),
`roster-changed` (the roster differs between the reviewed and the live
base and either has two or more people; a change between no roster and a
roster of one keeps the one-person rule), `people` (an unreadable roster
reading).

## Working with a second person

Before the second person is added, two things the gate cannot do itself:

- **Protect the base branch.** The roster is only as protected as the branch
  it is read from. A ruleset on the base branch must block direct pushes,
  force pushes and deletion, so that only gate-landed changes reach it;
  otherwise anyone with write access can edit the roster directly.
- **Run this version everywhere that integrates.** Installed environments
  from before the roster ignore `.agents/people.json` and land an agent PASS
  under two people. Release and activate this version for every runtime that
  integrates in the repository first.

1. The owner adds the person to `.agents/people.json` in a pull request of
   its own. It lands under the rule of the roster it starts from (the owner
   alone); from then on the rule for two people applies, including to
   pull requests reviewed before it landed: an agent's PASS on them no longer
   lands, and they need the second person's approval.
2. The second person needs write access to the repository and its pull
   requests; nothing else is installed for them. Their agents work as before.
3. Whoever directs an agent on a change confirms the pull request's head
   once it is ready for review (step 1 above), before any review of that head,
   then asks the other person to review. After a further push, confirm the new
   head before it is reviewed again.
4. The other person reviews, with or without their own agents, and approves
   with the formal review (step 2). Either person can block: with a canonical
   `BLOCK` line in a comment or in a review body, or with a formal review
   requesting changes. A BLOCK line binds one head: it stands for that head
   whatever base it names (a re-review on a newer base does not lift it), but
   not for a later push. A request for changes stands, across later pushes,
   until the same person approves or the review is dismissed; the approval
   cited for landing must be the approver's latest approval, request for
   changes or dismissed review (a later comment-only review does not count),
   so dismissing the approver's later withdrawal does not bring the earlier
   approval back. A person lifts their own BLOCK only by deleting the
   comment: with two or more people, an edited comment by a person on the
   roster refuses every landing until it is deleted or the head changes.
5. The author runtime integrates (step 3).

## Limits in phase 1

- The landing route for two or more people is the `agentic-task integrate`
  command. The verified review workflow's bounded reader and the merge hook
  refuse a landing under two or more people, because they cannot yet read
  reviews, confirmations or commits.
- People are GitHub logins (HC-D3). A login that is renamed and re-registered
  by someone else would inherit the place on the roster until the roster is
  changed.
- Anyone with write access can delete a comment or dismiss a review. A
  deleted BLOCK comment, or another person's dismissed request for changes,
  no longer refuses; both stay visible in the pull request's timeline.
- The gate does not check who dismissed a review. It relies on the
  repository's ruleset for who may dismiss reviews; only the approver's own
  dismissed review is scored (it keeps a withdrawal standing).
- Edits to a review body leave no trace the gate can read: GitHub's REST API
  shows no edit time for a review, unlike a comment. Removing a BLOCK line
  from a review, or adding the canonical PASS line to a plain approval,
  cannot be detected; a BLOCK or approval in a review body is only as
  durable as the account permissions around it.
- An account is not a person. "An agent's review never lands a change" holds
  for App and bot identities; an agent session that holds a person's own
  GitHub token can post that person's confirmation or approval. Keeping agent
  sessions off people's tokens is credential isolation, a later phase.
- Human principal grants that are not scoped to a work object trust the fixed
  owner only, as before the roster; scoped grants use the roster of the work
  object's repository.
- The `claim` binding, requests, reminders and the board follow in later
  phases.
