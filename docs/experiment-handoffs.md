# Experiment handoffs and independent result review

An experiment handoff records a hypothesis, the data and its provenance, the
method, a result artifact, and an explicit verdict on the hypothesis. Add an
`experiment` object to the ordinary handoff input. Each draft, independent
review and author response is a new immutable handoff under
`.agents/handoffs/<task-id>/`. Ordinary handoffs and the existing
[study records](study-handoffs.md) remain compatible.

This schema feature does not upgrade installed releases or run an experiment.
The synthetic examples and tests establish record behavior only. A real POC
experiment, its result review and any installation remain separate work.
Use a development checkout containing this feature until an independently
reviewed candidate is installed:

```sh
PYTHONPATH=src .venv/bin/python -m agentic_task.continuity handoff \
  --repo /absolute/path/to/experiment-repo < draft.json
PYTHONPATH=src .venv/bin/python -m agentic_task.continuity validate-handoff \
  --repo /absolute/path/to/experiment-repo < complete-handoff.json
```

The writer returns a path and a complete handoff. Feed that complete handoff,
not the command's outer response object, to `validate-handoff`. Confirm that
the output's entire `experiment` value equals the input: a successful command
that omits the payload is a failed transfer. Normal repository identity and
safe `changed_paths` checks still apply.

## The claim

This is a synthetic additional `experiment` field. Its artifact digests are
for the exact UTF-8 bytes `2\n` and `4\n`; it represents no real POC result.

```json
{
  "author_runtime": "codex",
  "hypothesis": {"id": "h1", "text": "Doubling the input yields four."},
  "data": [{
    "id": "d1",
    "reference": "fixture/input.txt",
    "sha256": "sha256:53c234e5e8472b6ac51c1ae1cab3fe06fad053beb8ebfd8977b010655bfdd3c3",
    "provenance": "Synthetic test input, created by this fixture."
  }],
  "method": {
    "id": "m1",
    "description": "Multiply input by two.",
    "reference": "Synthetic fixture method, revision 1",
    "data_ids": ["d1"]
  },
  "result": {
    "id": "r1",
    "method_id": "m1",
    "artifact": {
      "reference": "fixture/result.txt",
      "sha256": "sha256:7de1555df0c2700329e815b93b32c571c3ea54dc967b89e81ab73b9972b72d1d"
    },
    "summary": "The output is four."
  },
  "verdict": {
    "hypothesis_id": "h1",
    "result_id": "r1",
    "outcome": "supported",
    "rationale": "The synthetic output equals the expected value."
  },
  "limitations": ["One synthetic input; no claim about other inputs."]
}
```

Hypothesis, data, method and result IDs must be unique across the record.
The method names one or more listed data IDs; the result names that method;
the hypothesis verdict names that hypothesis and result. Its `outcome` is
`supported`, `not_supported` or `inconclusive`, with an explicit rationale.
Use `inconclusive` when the evidence cannot decide the hypothesis. It is not
an independent review verdict.

Data and result references must identify retrievable artifacts. Their
`sha256` fields identify exact bytes. Describe collection, selection,
transformation and version information in data `provenance`, and identify
the exact code/notebook revision and procedure in the method's `reference`
and `description`. The record does not fetch or execute references, inspect
their bytes, or infer scientific validity from a syntactically valid hash.

## Review and response

The independent reviewer preserves the complete claim and adds `review`:

| Field | Meaning |
|---|---|
| `reviewer_runtime` | `claude`, `codex`, `mistral` or `human`, different from `author_runtime` |
| `subject_sha256` | `experiment_digest(experiment)` from `agentic_task.experiment` |
| `verdict` | Explicit `PASS` or `BLOCK` for the recorded experiment claim |
| `findings` | Unique `id`, `subject_id`, `severity` and `detail` per finding |

A finding's `subject_id` names a hypothesis, data, method or result ID, or
is null for the whole experiment, including its verdict and limitations.
Severity is `blocking` or `nonblocking`. `BLOCK` requires at least one
blocking finding; `PASS` forbids blocking findings. Empty findings require
an explicit `PASS`: no validator invents one. A well-founded negative or
inconclusive experiment result can receive `PASS`; the reviewer is assessing
the evidence and reasoning, not rewarding a positive hypothesis outcome.

The author can append `response` in a new handoff. It contains
`review_sha256 = experiment_review_digest(experiment["review"])` and
`dispositions`, each with a known `finding_id`, `action` (`addressed`,
`declined` or `deferred`) and a nonempty `response`. Each finding can have at
most one disposition. Partial or empty responses are valid and leave the
remaining findings unanswered. A response requires a review. It never
changes `BLOCK` to `PASS` or resolves a finding by itself.

The claim digest excludes only `review` and `response`. The review digest
includes every review field, including its claim digest, reviewer, verdict
and findings. Both use SHA-256 over UTF-8 JSON with sorted object keys,
`ensure_ascii=False`, separators `(',', ':')`, and no non-finite numbers;
prefix the lowercase hex with `sha256:`. Object key order does not matter;
array order and all text do. Invalid Unicode is rejected.

Changing the claim requires a fresh independent review. Changing the review
requires a fresh author response. Preserve earlier handoffs and their exact
content. An author responding to the original review retains the original
claim, then places a corrected claim in a distinct draft for re-review.
The handoff's `source_runtime` identifies whoever writes that stage; it
need not equal the experiment's original `author_runtime`.

Python schema validation and both continuity entrypoints enforce these
cross-references and digest bindings. Generic JSON Schema tools check only
the structural part. Runtime names and recorded verdicts are declarations,
not authentication, merge approval or task completion authority. Review
authorization and actual runtime independence still come from the workflow's
primary records.

## Independent reviewer checklist

1. Retrieve the exact data and result artifacts and compare their byte hashes.
   Confirm provenance, inclusion/exclusion decisions and transformations.
2. Read the hypothesis and decision criterion. Inspect the exact method and
   code revision; check controls, leakage, baselines, sample size and relevant
   uncertainty. Reproduce the calculation when feasible, recording limitations.
3. Inspect the actual result, not only its summary or a passing test log.
   Check counts, shape, units and at least one spot value. Assess whether the
   result supports the stated verdict, including negative or inconclusive cases.
4. Record findings against the exact claim digest. Review the reasoning and
   limitations as well as the code. Write a separate immutable review with
   your actual runtime and an explicit verdict.
5. Check author dispositions against the exact review digest. Corrections
   that alter the claim need another review; an `addressed` label is no proof.

For an experiment result commit, `Verified-by:` names the exact artifact and
its digest, plus the command/check and what it established. For example:

```text
Verified-by: check-result — fixture/result.txt
 sha256:7de1555df0c2700329e815b93b32c571c3ea54dc967b89e81ab73b9972b72d1d
 equals the expected synthetic value 4
```

Use the real result's artifact and digest in real work; a code test alone
does not verify an experimental claim. Retain the independent result review
alongside the result and link it from the experiment's documentation.
