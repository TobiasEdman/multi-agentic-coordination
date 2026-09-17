# Preserve complete JSON snapshots in PostgreSQL

Task 0020 supports the user-approved two-person collaboration goal (task 0019).
A real PostgreSQL 17.10 test reproduced `UntranslatableCharacter` when the
production snapshot adapter persisted a registered clone. Internal map keys
use NUL delimiters; jsonb rejects these even when JSON-escaped.

The snapshot is opaque to SQL: consumers read the full state and deserialize
it in Python. Use PostgreSQL json for this column, retaining valid JSON checks
and the exact object shape, rather than introducing a second domain-key codec.
Keep all other jsonb columns as they are. Add a forward migration for existing
databases and change the insert cast; never edit an applied migration.

Verify on a real isolated database: existing row content/hash/sequence/time,
immutable triggers and restricted grants survive the migration; NUL keys and
values remain distinct from literal escape strings; replays deduplicate;
downgrade with incompatible contents refuses atomically and preserves data.
This task does not migrate or activate a deployed service.

PostgreSQL documents jsonb's rejection and json's storage behavior:
[PostgreSQL 17 JSON types](https://www.postgresql.org/docs/17/datatype-json.html).
JSON processing functions can still reject these escapes; read the stored
snapshot whole, as the current service and provisioning readers do.

## Canonical approval state

The nested approval state uses version `2` to serialize sets and frozensets
in a stable order. Lists, tuples, mapping pairs and domain types retain their
existing semantics. Earlier version-1 exports could represent the same roles
in different orders; an export could then revisit a historical snapshot hash
and violate the append-only history's unique project/hash constraint.

Readers accept approval versions `1` and `2`. The first operation that exports
restored version-1 approval state writes a version-2 snapshot; its format
version separates it from the existing version-1 history. Old rows and the
latest-sequence guard remain intact. Indexed heartbeats do not export approval
state, so they do not trigger this transition. Repeated exports and replays
after the transition deduplicate normally.

Older binaries reject approval version `2`. A code rollback therefore needs
a reader that supports this format; it must not rewrite historical snapshots
to make them readable by an older binary. This source change does not migrate
or activate a deployed service.

Regression coverage lives in `tests/test_approval_state.py` and
`test_legacy_approval_order_history_upgrades_once` in
`tests/test_indexed_sessions.py`. The PostgreSQL test preserves both legacy
role orders in history, replays the original authenticated session request,
and checks the migration, immutable old rows and replay after adapter restart.
