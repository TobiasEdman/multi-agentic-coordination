# Start here

For a team that wants agent reviews on the pull requests in its own
repository. Read this page first. It links to the rest only where you need
the detail, and [the index](README.md) says which documents you can skip.

## What you get

- `agentic-task queue` reports what blocks each open pull request and whose
  move is next. It only reads.
- `agentic-task dispatch` starts a headless review of each pull request that
  waits for one, on your machine with your own Claude Code or Codex login,
  and posts the findings and a verdict on the pull request.
- Conventions for your `AGENTS.md`: branch names, commit trailers, how a
  review is bound to the exact head.

## Check these four limits first

Each one stops `dispatch` before any step below helps.

1. **Posting needs the maintainer's GitHub App.** Findings and verdicts are
   posted by the Coordinator App (`multi-agentic-coordinator`), which the
   [App spec](governance/github-apps-spec.md) creates installable only on
   the maintainer's account. The gate accepts an agent's verdict from no
   other author. On any other account a dry run works and nothing is posted.
2. **The reviewer is another vendor's runtime.** `dispatch` asks Codex to
   review Claude's work and Claude to review Codex's, and that runtime's CLI
   must be installed and logged in on your machine. A team on one vendor
   gets no headless review: review in a live session with another model, or
   add the advisory CI review, which is no verdict
   ([cross-vendor review §2](cross-vendor-review.md#2-advisory-ci-review-lane-optional)).
3. **Run it from a source checkout.** No published release includes
   `dispatch` ([release 0.7.9](releases/0.7.9.md), known issue 4).
4. **`uv` and a logged-in `gh` must be installed.** Both commands read GitHub
   through `gh`.

## Try it

1. **Install the toolkit** from source. You do not need `init` for this.

   ```bash
   git clone https://github.com/TobiasEdman/multi-agentic-coordination.git
   cd multi-agentic-coordination && uv sync
   ```

   Run its commands from the top-level directory of your own repository's
   checkout with `uv run --project <toolkit> agentic-task …`, where
   `<toolkit>` is that clone.

2. **Name branches** `<initials>/<runtime>/<slug>` or
   `agent/<initials>/<runtime>/<slug>`, for example `te/claude/measure`. The
   runtime in the name is the author; the other runtime reviews.

3. **Push these files to your default branch on GitHub.** `dispatch` reads
   them from there, never from a pull request:

   | File | Copy from the toolkit |
   |---|---|
   | `.agents/review-dispatch.json` | write it; example in [headless review](headless-review.md#the-declaration) |
   | `.agents/review-dispatch.schema.json` | `.agents/review-dispatch.schema.json` |
   | `.agents/prompts/reviewer-system-contract.md` | same path |
   | `.agents/prompts/pragmatic-reviewer.md` | same path; the lens called `quality` |

   Add `security-reviewer.md` or `docs-reviewer.md` too if the declaration
   asks for the `security` or `docs` lens.

4. **See what would happen.** Run `git fetch origin` first: both commands
   read the default branch and the pull-request heads from your checkout.

   ```bash
   uv run --project <toolkit> agentic-task queue . --owner <owner> --repo-name <repo>
   ```

   ```bash
   uv run --project <toolkit> agentic-task dispatch . --owner <owner> --repo-name <repo> --dry-run
   ```

   A pull request is reviewed when it is not a draft, targets the protected
   default branch (see below if it is not), contains its tip, and has no
   verdict yet. A dry run starts no
   review and posts nothing; it only asks each reviewer CLI for its version
   and help. Each open pull request gets one line. A review it would start
   shows its command; any other line says why not. A team on one vendor sees:

   ```
   #6    codex/quality head=1e92bd9a872e skipped: codex is not allowed to review headless by .agents/review-dispatch.json; claude's vendor (anthropic) is the only available vendor (V=1), and a same-vendor review with another model is not dispatched headless yet (docs/headless-review.md, One vendor)
   ```

5. **Post for real** only where the Coordinator App is installed; see
   [running it](headless-review.md#running-it).

## If your default branch is not protected

By default `dispatch` skips a pull request whose base has no branch
protection, because `integrate` would refuse to land it. If your repository
is tier 1 (text) or tier 2 (code without operating duty), declare that in
`AGENTS.md` on the default branch, for example
`- **Cooperation tier:** 2 — experiment`, and pass `--review-only`
([details](headless-review.md#review-only-on-an-unprotected-base)). The tier
also changes landing rules
([conventions §11](conventions-multi-agent.md#cooperation-tiers)).

## Two people

If you land through `agentic-task integrate` with two or more people in
`.agents/people.json`, an agent's verdict is a review, and another person
approves the exact head. [people](people.md) has the details and the tier 2
exception.

## When you need more

- What one `dispatch` run does and isolates: [headless-review.md](headless-review.md).
- Who counts as an independent reviewer, and V: [people.md](people.md).
- Everything else: [the index](README.md).
