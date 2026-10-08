# Exact repository deployment binding

Task 0056 introduces `DeploymentProfile`, one frozen context per invocation or
service instance. It holds the logical organization and project, immutable
GitHub repository ID, exact HTTPS remote and owner/name, branch, service App
identity, policy path, check producers, and versioned protection selector.
Nested producer mappings are copied and made immutable. Strict construction
rejects malformed IDs, unresolved placeholders, duplicate JSON keys, unknown
fields/selectors, unsafe branches, and inconsistent remote/App identities.

The logical `organization_id` is an internal authority domain. It does not
assert that a GitHub owner is an Organization. Personal hosting remains valid
for compatibility/native integration and disabled registration. This change
does not implement personal rulesets or relax the existing Organization-only
classic-protection evidence checks.

## Supported core operations

Lower-level callers may pass an explicit context for pure manifest/catalog
validation, and synthetic provision-operation signing and verification.
With an explicit context, `ensure_disabled_registration` can insert or verify
exactly one disabled repository row, with null active-policy fields. It creates
the required logical organization row if absent; it creates no people, devices, clones, catalog
records, sessions, bearer credentials, or authorization nonces.

Both disabled registration and pilot identity provisioning acquire the
immutable GitHub repository-ID advisory lock first, then the project lock,
inside the same transaction. They inspect repository-ID aliases across all
projects before inserting or doing dependent work. Disabled registration
with an explicit context compares the complete identity and inactive state
inside that transaction. Conflicts roll back without changing any row. Pilot provisioning retains
its separate existing idempotence behavior, including credential replay.
The default pilot migration seeds a disabled bootstrap row when absent. On
redeployment it validates an existing row against its stored pilot owner and
immutable scope, preserving its activation, policy and emergency-stop state.
This allows migration after a signed owner rebind or activation. Explicit
contexts, including an explicit pilot context, remain strictly disabled-only.
There is no new database uniqueness migration: the two supported insertion
paths enforce this invariant together. Direct SQL by an owner remains outside
that API contract.

Fixture tenant values in tests are explicitly synthetic. They are not evidence of
actual repository IDs, App installations, principals, model identities, or
service origins. No non-pilot principal or credential provisioning is
supported.

## Pilot authority remains explicitly bound

Operational entry points have no profile flag, environment selector, or profile
file loader. Existing pilot bootstrap constants remain compatibility aliases
for unchanged worker/effect modules. The service derives its current frozen
owner from the stored pilot registration. Policy resolution retains that
binding for the lifetime of the instance and refuses an unexpected later owner
change.

Full provisioning, activation, rebind, rotation, backend factory create/restore,
GitHub merge gateway construction, assignment credential issuance, policy
evidence signing, and service construction require the exact reviewed pilot
identity **and** policy settings. A matching project label alone is insufficient.
Factory restore also rejects a foreign enabled in-memory repository binding.
Lower-level generic coordination, effect, and storage libraries are not claimed
to be pilot-only; their operational pilot entry points remain restricted.

A separately signed owner rebind remains supported. The authorization is checked
against the proposed manifest/context; the locked current database row is
independently validated against the current pilot context. Repository ID,
project, domain, branch, service identity, inactive-state checks, provisioning
audit, and immutable-ID update conditions remain enforced. Tests retain the
`ApprovedPilotOwner` rebind and subsequent activation sequence on PostgreSQL.

## Signature scope

The Ed25519 operator wire format and domain separator are unchanged. Before
signing or verifying, every corresponding context/manifest identity field must
match. Verified `OperatorAuthorization` retains the project, complete manifest
identity tuple, operation, and manifest hash. Each mutation consumer compares
those values against its selected context before consuming a nonce or writing
state. Rotation and activation also compare the locked current registration;
rebind compares the proposed authorization while independently validating the
locked current owner. Non-pilot signing/verification accepts only
`pilot.identity.provision`, and that artifact cannot authorize full provisioning.

The signature authenticates the existing manifest, not profile-only CI producer
maps, policy paths, protection selectors, or other settings absent from the
manifest. A context digest is only a local comparison value. Neither one grants
service authority. Active pilot guards compare those unsigned settings to the
reviewed binding; policy evidence independently checks exact producers, private
repository and Organization ownership, default branch, freshness, and a head
reread. Existing replay protection and restricted database roles remain required.

## Verification and boundary

Tests use synthetic JSON, local Ed25519 keys, and disposable PostgreSQL. They
cover independent interleaved contexts, unchanged signed bytes, all retained
identity fields, active guard refusal, exact disabled registration, complete-row
preservation, both insertion paths waiting on the shared lock, concurrent
cross-project collisions, and signed pilot owner rebind followed by
activation. No GitHub, model, production credential, or live-service call is
needed.

This is reusable source support for disabled registration and pure validation.
Compatibility/native task coordination is distinct from governance service
authority. tenant activation still requires separately reviewed selection,
protection evidence, real identities and credentials, deployment, and operational
acceptance. This refactor does not supply them.
