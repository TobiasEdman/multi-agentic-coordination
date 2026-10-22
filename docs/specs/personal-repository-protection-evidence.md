# Personal repository structural evidence (dormant C2)

This source-only contract supports the dormant selector
`personal-update-ruleset-plus-classic-v1`. It is not a collector, entitlement
check, active policy source, merge authorization or activation receipt. All C2
examples and tests are synthetic. Names and numeric ID ranges do not establish
provenance: the reusable core validates supplied structure and equality only.

## Raw JSON and canonical bytes

`parse_personal_json` accepts only UTF-8 bytes or text. The encoded input must
be at most 1,048,576 bytes **before** JSON parsing. Root objects/arrays count as
container depth one; at most 32 container levels and 10,000 total object
members plus array elements are accepted. Duplicate keys at any depth,
non-finite numbers (including exponent overflow), invalid UTF-8, lone Unicode
surrogates and unsupported JSON values are refused. Mapping/canonical inputs
also reject cycles and non-string keys. Shared aliases without cycles are
copied by value and count at each occurrence. Parser recursion failures are
refusals, not evidence.

`canonical_personal_json` emits UTF-8 bytes using sorted keys, compact
separators, `ensure_ascii=True` and finite numbers. It preserves array order
and Unicode codepoints without normalization. Its canonical output must also
fit 1,048,576 bytes. Validation counts that cumulative canonical byte budget
before materializing encoded output, including each repeated alias, escaped
string codepoint and delimiter. A cheap per-string length check precedes
Unicode scanning; integer bit lengths are bounded before decimal conversion.
The final encoder also stops accumulation at the byte limit. Oversized
already-parsed values therefore cannot first create an arbitrarily large
canonical string merely to measure it. This is versioned Python JSON
encoding, not RFC 8785.
Integers and floats retain their representations (`1` differs from `1.0`;
`-0.0` is retained). IDs, page numbers and epochs require Python `int`, excluding
booleans and floating encodings. Existing governance policy schema numeric
semantics are unchanged, including its acceptance of integral JSON numbers
where that schema permits them.

The explicit `verify_personal_snapshot` Mapping entry point checks bounds,
shape and types and takes an independent copy. It cannot recover duplicate
keys discarded by a caller's parser. `verify_personal_snapshot_json` is the
raw boundary. The fixture builder and consumer accept raw JSON only, never
convert caller Mappings into supposedly duplicate-safe input. Raw context
uses `parse_personal_context`; an already constructed `DeploymentProfile` is
a typed local expectation, not proof that its original source was parsed
without duplicate loss. Nested signed context and policy use the shared
bounded parser. Outer envelope limits apply separately: a maximum-size
snapshot need not fit inside an envelope.

## Exact normalized snapshot schema

All objects below have **exactly** the listed keys. Every listed field is
required, including explicit null fields. Unknown fields at every level are
refused. Strings are exact and case-sensitive. SHA identifiers use 40
lowercase hexadecimal characters; SHA-256 values use 64. The context must be
an explicit `DeploymentProfile`, select this dormant selector and target
`main`. The expected positive numeric Integration App ID is a separate
argument; it is not inferred from the context or observation.

Snapshot top level:

```text
{
  schema_version: "personal-ruleset-snapshot-v1",
  repository: Repository,
  integration_app: {id: positive integer, slug: string},
  initial: Observation,
  final: Observation,
  content: {requested_ref: SHA, requested_path: string, blob_sha: SHA},
  policy: {commit: SHA, blob_sha: SHA, canonical_hash: SHA256, raw_json: string}
}
```

`Repository` is `{id, full_name, private, default_branch, owner}`. Its `id`
is a positive integer whose decimal spelling equals the context repository
ID. `full_name` is exactly `github_owner/github_repository`, `private` is
true, `default_branch` is `main`, and `owner` is exactly
`{id: positive integer, login: context.github_owner, type: "User"}`. There
is no independent owner numeric ID in `DeploymentProfile`: this observed
identifier is bound across the supplied records, not authenticated.

`integration_app.id` equals the separately expected App ID and its `slug`
equals the context App slug. The context already binds service identity to
`github-app:<slug>`.

Each `Observation` is `{repository: Repository, target, protection}`.
`target` is exactly `{ref: "refs/heads/main", head: SHA, protected: true}`.
`protection` is exactly `{classic: Classic, rulesets: Rulesets}`. Initial and
final repository, target and protection records must be canonically equal,
and both repository records equal the top-level repository.

`Classic` is exactly:

```text
{
  restrictions: null,
  required_pull_request_reviews: null,
  required_status_checks: {
    strict: true,
    contexts: [],
    checks: [{context: string, app_id: positive integer}, ...]
  },
  enforce_admins: {enabled: true},
  allow_force_pushes: {enabled: false},
  allow_deletions: {enabled: false}
}
```

Check names are unique and the name-to-App map equals the context's
`required_check_apps` plus `governance_check` mapped to the separately
expected Integration App ID. Ordering is retained in the canonical snapshot
but does not change that map comparison. Classic checks/admin/history guards
are never put into the App-bypassed ruleset. The absent classic pull-request
review gate preserves the direct-ref CAS composition; this contract does not
change it into ordinary pull-request merging.

`Rulesets` is `{enumeration: [Page, ...], details: [Detail],
applicability: [Page, ...]}`. Page arrays are nonempty and numbered
contiguously from one. Every page is exactly
`{page, repository_id, ref, entries, next_page}`. `repository_id` equals the
snapshot/context repository ID, `ref` is `refs/heads/main`, and `entries` is
an array. Nonterminal `next_page` equals the following integer; terminal
`next_page` is null. There must be exactly one entry across all enumeration
pages and exactly one entry across all applicability pages. Empty pages are
allowed as transcript records, but never substitute for the required entry.
A consistent supplied transcript does not prove visibility of every GitHub
ruleset or that pagination was actually followed.

The sole enumeration entry is exactly
`{id, source_type, source, target, enforcement}`, matching its detail's same
fields. `id` is a positive integer, `source_type` is `Repository`, `source`
is the exact owner/name, `target` is `branch`, and `enforcement` is `active`.

The sole `Detail` is exactly:

```text
{
  id: positive integer,
  source_type: "Repository",
  source: "<context owner>/<context repository>",
  target: "branch",
  enforcement: "active",
  conditions: {ref_name: {include: ["refs/heads/main"], exclude: []}},
  rules: [{type: "update", parameters: {update_allows_fetch_and_merge: false}}],
  bypass_actors: [{actor_type: "Integration", actor_id: expected App ID,
                  bypass_mode: "always"}]
}
```

The sole applicability entry is exactly
`{ruleset_id, source_type, source, type, parameters}`: its ID/source match
the detail and its type/parameters match the sole update rule. Additional or
inherited rulesets, disabled/evaluate modes, wildcards, exclusions, extra
rules, extra bypass actors and missing/inconsistent records are refused.
This is deliberately not a general ruleset expression evaluator.

The policy record retains raw UTF-8 JSON as text. It must match separately
supplied `policy_json` bytes exactly. Both are parsed at the shared boundary;
the parsed policy must pass the unchanged governance policy schema and
semantic validator. Its project, service, canonical remote and repository ID
match the context, and its target branches are exactly `["main"]`.
`protected_policy_paths` contains both the schema-required canonical path and
`context.policy_path`, including when those paths differ.

The following equalities are checked without requiring any signature:

```text
initial.target.head = final.target.head = policy.commit
  = content.requested_ref = expected_policy_commit
policy.blob_sha = content.blob_sha = expected_policy_blob_sha
SHA256(canonical(parsed policy)) = policy.canonical_hash = expected_policy_hash
content.requested_path = context.policy_path
```

The blob is an observed identifier: this core neither computes a Git blob
nor proves that a commit tree contains it. The full canonical snapshot,
including the raw policy spelling, is hashed again; asserted hashes and
summary booleans are insufficient. Matching initial/final records do not
prove an atomic observation and cannot detect a change-and-restore event.

## Pure APIs and immutable result

`verify_personal_snapshot(snapshot, *, context, expected_integration_app_id,
expected_policy_commit, expected_policy_blob_sha, expected_policy_hash,
policy_json)` and its raw counterpart return `PersonalStructuralProof`.
It holds only immutable strings/bytes: context/snapshot digests, policy
commit/blob/hash, canonical snapshot/policy bytes and raw policy bytes.
There are no authenticated, active, merge, activation or observation-time
fields. Mutable caller data cannot change a returned result. The core has
no client, database, environment, credential loader or mutable global
context. Pure verification performs no I/O.

## Separate synthetic fixture envelope

`build_personal_fixture` accepts a raw snapshot, all independent expected
bindings above, a bytes key of at least 32 bytes, an explicit callable
returning a timezone-aware `datetime`, and an integer TTL from 1 through
300. It returns canonical raw envelope bytes. The thin public producer is
`policy_verifier.build_personal_fixture_bundle`.

Every envelope has exactly these fields:

```text
schema_version: "personal-policy-synthetic-fixture-v1"
provenance: "synthetic-fixture"
context: complete DeploymentProfile.to_dict() mapping
context_digest: recomputed SHA256 of canonical context
selector: "personal-update-ruleset-plus-classic-v1"
integration_app: {id: separately expected App ID, slug: context App slug}
repository_owner: {id: observed positive integer, type: "User"}
target: "refs/heads/main"
snapshot: complete normalized snapshot
snapshot_digest: recomputed SHA256 of canonical snapshot
policy: {commit, blob_sha, canonical_hash, raw_json} as above
created_at: nonnegative integer epoch
expires_at: nonnegative integer epoch
signature: lowercase hexadecimal HMAC-SHA256
```

The HMAC covers the shared canonical encoding of every field except
`signature`, prefixed by the ASCII domain
`multi-agentic-personal-policy-synthetic-fixture-v1` followed by one NUL.
It authenticates bytes to the supplied fixture key only. It neither reuses
nor upgrades the operational v1 evidence domain.

`consume_personal_fixture(envelope_json, key, *, context,
expected_integration_app_id, expected_policy_commit, expected_policy_blob_sha,
expected_policy_hash, policy_json, now)` accepts raw JSON and independently
expected bindings; `now` is an explicit callable returning a nonnegative
strict integer epoch. It re-parses and validates all signed contents,
recomputes context/snapshot/policy digests, re-runs the same structural core,
checks the signature with constant-time comparison and checks lifetime.
A newly valid signature cannot rescue structurally invalid contents. The
thin public consumer is `pilot_service.consume_personal_fixture_bundle`.

Both clocks are called only after structural validation. The producer rejects
naive or pre-epoch times. The consumer requires
`created_at <= now < expires_at` and `1 <= expires_at-created_at <= 300`.
There is no replay cache: an unchanged fixture can be consumed repeatedly
inside that bounded window and is refused at expiry. No result asserts
observation age. A freshly re-signed old but structurally consistent snapshot
can pass **as a fixture only**; creation/expiry dates describe its envelope,
not fresh GitHub observations or point-in-time protection.

## Operational boundary and later prerequisites

Existing v1 signing, transport, policy production and active guards remain
unchanged. An all-null v1 sentinel may still return inactive evidence for an
explicit personal context when disabled or emergency-stopped, with
`active=false`, `protected_branch_verified=false`, `policy=None`. Enabled
without emergency stop refuses. Personal populated evidence and these
fixture envelopes cannot return active evidence. Existing consumers may
perform their ordinary bounded file/clock/registration reads before refusing;
this is not authorization to create stores, issue credentials or cause
external effects. Explicit personal-context application construction refuses
before store creation. Pilot owner-rebind semantics stay unchanged.

Ordinary context digests and existing manifest signatures gain no operational
authority. Live adoption still needs independently reviewed authenticated
collection, raw upstream semantic preservation before normalization, full
visibility and collection-consistency bounds, entitlement and Integration
App authority, trusted deployment bindings, reviewed release/migration and
positive/negative enforcement canaries. This document makes no current
platform-plan or live-identity claim.

Retained design context is the admitted [task 0062](../../.agents/tasks/0062.json),
[deployment-profile source](../../src/agentic_task/deployment_profile.py),
[unchanged policy schema](../../src/agentic_task/governance_policy.py) and
[classic producer](../../src/agentic_task/policy_verifier.py). The layered
composition remains an inference to be tested operationally, not proof that
GitHub enforced any supplied fixture.

## Fixed canonical vectors

These literal bytes and SHA-256 digests are independent conformance vectors
(the expected bytes are not computed by the canonicalizer under test):

```text
{"a":[1,1.0,-0.0,true,null],"z":"\u00e9","\u00e9":"e\u0301"}
5e218cb25e70fe398d2e2a3e3a0a204086c12fb5c545a1be895a40e7f71d16a7

{"a":"line\n\"\\","b":[2,1]}
6d48f835a1240972ab36763b825bfa8bc5bc70ebd4f3fe6cdf3cc3033b25f5c4

{}
44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a
```

## Retained official-source research

The design inherited these references from the read-only **2026-10-08**
`personal-repo-governance-options.json` research artifact. They are retained
for traceability, not revalidated here and not a current entitlement or
live-enforcement claim:

- [About rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets)
- [Available rules](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)
- [Creating repository rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository)
- [Rules REST API](https://docs.github.com/en/rest/repos/rules)
- [Protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)

In particular, the proposed composition still needs live confirmation of
layered enforcement, complete rule/bypass visibility, applicable rules and
owner-plan support. The pure schema cannot establish any of those facts.
