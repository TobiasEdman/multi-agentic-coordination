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
