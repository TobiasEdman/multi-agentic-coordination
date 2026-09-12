"""Tests for agentic_task.channels — the declared coordination topology.

The regression these pin is concrete: on 2026-09-09/10 two sessions in a row
concluded a hosted peer was unreachable because it had no local session entry,
and one published that on the pull request it was blocking.  The declaration
plus these checks make that claim expressible only as a finding.

Derivation is offline; the fixtures are plain directories, no git needed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_task.channels import (
    Inventory,
    Participant,
    inventory_problems,
    load_inventory,
    render_inventory,
)

LIVE_CHANNEL = {"id": "github-pr-comment", "status": "live", "how": "gh", "note": ""}
INBOX_CHANNEL = {"id": "local-inbox", "status": "local-only", "how": "tell", "note": ""}


def _repo(tmp_path: Path, name: str = "demo") -> Path:
    repo = tmp_path / name
    (repo / ".agents" / "tasks").mkdir(parents=True)
    return repo


def _task(repo: Path, task_id: str, runtime: str | None, updated_at: str = "") -> None:
    created_at = "2026-09-01T09:00:00Z"
    payload: dict[str, object] = {
        "id": task_id,
        "subject": "fixture task",
        "status": "claimed" if runtime is not None else "pending",
        "created_at": created_at,
    }
    if runtime is not None:
        payload.update(
            {
                "claimed_by": f"te-{runtime}",
                "runtime": runtime,
                "claimed_at": created_at,
            }
        )
    if updated_at:
        payload["updated_at"] = updated_at
    (repo / ".agents" / "tasks" / f"{task_id}.json").write_text(json.dumps(payload))


def _declare(repo: Path, participants: list[dict], channels: list[dict]) -> None:
    (repo / ".agents" / "channels.json").write_text(
        json.dumps({"schema_version": "1", "participants": participants, "channels": channels})
    )


def _participant(runtime: str, locality: str, via: list[str]) -> dict:
    # No `posts_as`. The schema sets additionalProperties: false on a
    # participant, and this helper used to inject exactly that forbidden key —
    # so every test built a declaration its own shipped schema rejects, and the
    # suite therefore could not notice the checker accepting invalid input.
    # Keep this in step with .agents/channels.schema.json.
    return {
        "runtime": runtime,
        "agent": f"te-{runtime}",
        "session_locality": locality,
        "reachable_via": via,
        "note": "",
    }


def _codes(problems: list[tuple[str, str, str]]) -> list[tuple[str, str]]:
    return [(severity, code) for severity, code, _ in problems]


# --- ledger derivation ------------------------------------------------------


def test_ledger_runtimes_and_last_activity_come_from_task_files(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude", "2026-09-01T10:00:00Z")
    _task(repo, "0002", "claude", "2026-09-03T10:00:00Z")
    _task(repo, "0003", "codex", "2026-09-02T10:00:00Z")
    _task(repo, "0004", None)

    inventory = load_inventory(repo)

    assert inventory.ledger_runtimes == ("claude", "codex")
    assert inventory.last_activity["claude"] == "2026-09-03T10:00:00Z"
    assert inventory.last_activity["codex"] == "2026-09-02T10:00:00Z"


def test_unparseable_task_file_is_skipped_not_fatal(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude")
    (repo / ".agents" / "tasks" / "broken.json").write_text("{not json")

    assert load_inventory(repo).ledger_runtimes == ("claude",)


# --- declaration presence ---------------------------------------------------


def test_missing_declaration_with_multiple_runtimes_warns(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude")
    _task(repo, "0002", "codex")

    inventory = load_inventory(repo)

    assert inventory.declared is False
    assert ("warning", "channels-undeclared") in _codes(inventory_problems(inventory))


def test_missing_declaration_with_one_runtime_is_silent(tmp_path: Path) -> None:
    """A solo repo has no topology to get wrong; a check red everywhere is noise."""
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude")

    assert inventory_problems(load_inventory(repo)) == []


def test_non_object_declaration_is_an_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".agents" / "channels.json").write_text("[]")

    problems = inventory_problems(load_inventory(repo))

    assert _codes(problems) == [("error", "channels-declaration-invalid")]


def test_truncated_declaration_is_an_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".agents" / "channels.json").write_text("{not json")

    assert _codes(inventory_problems(load_inventory(repo))) == [
        ("error", "channels-declaration-unreadable")
    ]


# --- declaration versus ledger ----------------------------------------------


def test_ledger_runtime_absent_from_declaration_is_an_error(tmp_path: Path) -> None:
    """Both AGENTS.md and .agents/README.md say doctor FAILS on this drift.

    It used to be a warning, and the CLI exits 1 only for errors — so doctor
    exited 0 while the documentation promised otherwise. The check that exists
    to catch drift had drifted from its own contract.
    """
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude")
    _task(repo, "0002", "codex")
    _declare(repo, [_participant("claude", "local", ["github-pr-comment"])], [LIVE_CHANNEL])

    problems = inventory_problems(load_inventory(repo))

    assert ("error", "channels-participant-undeclared") in _codes(problems)
    assert "codex" in " ".join(message for _, _, message in problems)


def test_declared_topology_matching_the_ledger_is_clean(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude")
    _task(repo, "0002", "codex")
    _declare(
        repo,
        [
            _participant("claude", "local", ["github-pr-comment"]),
            _participant("codex", "hosted", ["github-pr-comment"]),
        ],
        [LIVE_CHANNEL],
    )

    assert inventory_problems(load_inventory(repo)) == []


def test_reference_to_undefined_channel_is_an_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _declare(repo, [_participant("claude", "local", ["carrier-pigeon"])], [LIVE_CHANNEL])

    assert ("error", "channels-unknown-reference") in _codes(
        inventory_problems(load_inventory(repo))
    )


def test_reference_to_inactive_channel_is_an_error(tmp_path: Path) -> None:
    """A fail-closed service is not a way to reach anyone, however well documented."""
    repo = _repo(tmp_path)
    inactive = {"id": "governance-service", "status": "inactive", "how": "svc", "note": ""}
    _declare(repo, [_participant("codex", "hosted", ["governance-service"])], [inactive])

    assert ("error", "channels-unusable-reference") in _codes(
        inventory_problems(load_inventory(repo))
    )


def test_hosted_participant_reachable_via_local_channel_is_an_error(tmp_path: Path) -> None:
    """The exact 2026-09-10 mistake, now unrepresentable without a finding."""
    repo = _repo(tmp_path)
    _declare(repo, [_participant("codex", "hosted", ["local-inbox"])], [INBOX_CHANNEL])

    codes = _codes(inventory_problems(load_inventory(repo)))

    assert ("error", "channels-hosted-via-local-channel") in codes


def test_local_participant_may_use_a_local_only_channel(tmp_path: Path) -> None:
    """Reachability is a property of the pair: local-only carries local peers fine."""
    repo = _repo(tmp_path)
    _declare(repo, [_participant("claude", "local", ["local-inbox"])], [INBOX_CHANNEL])

    assert inventory_problems(load_inventory(repo)) == []


# --- rendering --------------------------------------------------------------


def test_render_reports_participants_channels_and_last_activity(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _task(repo, "0001", "codex", "2026-09-02T10:00:00Z")
    _declare(repo, [_participant("codex", "hosted", ["github-pr-comment"])], [LIVE_CHANNEL])

    rendered = render_inventory(load_inventory(repo))

    assert "codex" in rendered
    assert "hosted" in rendered
    assert "github-pr-comment" in rendered
    assert "2026-09-02T10:00:00Z" in rendered


def test_render_states_plainly_when_nothing_is_declared(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    assert "not declared" in render_inventory(load_inventory(repo))


# --- this repository's own declaration --------------------------------------


def test_repo_declaration_is_structurally_valid() -> None:
    """Dogfooding: the shipped declaration must satisfy its own schema.

    Deliberately NOT `errors == []`. This repository currently has one real
    ledger drift — `.agents/tasks/0018.json` carries runtime `Codex` against a
    lowercase enum — which the check is supposed to report and which belongs to
    the Codex participant to correct. Since every carrier is now validated
    against the authoritative task schema before its runtime is derived, that
    capitalised runtime fails the enum and 0018 surfaces as a
    `channels-ledger-unreadable` carrier rather than contributing `Codex` and
    tripping `channels-participant-undeclared`; either way the finding stays
    explicit and belongs to Codex. Asserting zero errors here would mean either
    suppressing a true finding or pinning someone else's defect into this suite.
    Assert what this PR owns: the declaration parses, declares both
    participants, and produces no schema or reference errors of its own.
    """
    repo = Path(__file__).resolve().parents[1]
    inventory = load_inventory(repo)

    # The known 0018 drift, in whichever form the schema-validated ledger emits
    # it, is owned by Codex and excluded here.
    known_0018 = {"channels-participant-undeclared", "channels-ledger-unreadable"}
    assert inventory.declared is True
    assert {p.runtime for p in inventory.participants} >= {"claude", "codex"}
    own = {
        code
        for severity, code, _ in inventory_problems(inventory)
        if severity == "error" and code not in known_0018
    }
    assert own == set(), f"declaration has errors of its own: {sorted(own)}"


def test_repo_declaration_publishes_no_unverifiable_identity() -> None:
    """The first revision shipped `posts_as: TobiasEdman` for Codex and it was
    false within a day, while doctor never checked it. An offline checker
    cannot authenticate an identity, so the field is gone rather than wrong."""
    raw = json.loads(
        (Path(__file__).resolve().parents[1] / ".agents" / "channels.json").read_text()
    )
    for participant in raw["participants"]:
        assert "posts_as" not in participant


# --- round 2 of PR 50: the declaration is input, not truth ------------------
#
# The first revision called this file a source of truth while treating the
# literal string `status: live` in the same editable file as proof, and never
# validating what it published. Review found it already carried a false
# identity. These pin the corrected posture: validate the input, derive what
# the repository can actually show, and label the rest unverified.


def _write_raw(repo: Path, payload) -> None:
    (repo / ".agents" / "channels.json").write_text(json.dumps(payload))


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({"schema_version": "1", "participants": 1, "channels": []}, "participants not a list"),
        ({"schema_version": "1", "participants": [], "channels": 1}, "channels not a list"),
        ({"schema_version": "9", "participants": [], "channels": []}, "unknown schema version"),
        (
            {"schema_version": "1", "participants": [{"runtime": "claude"}], "channels": []},
            "missing locality",
        ),
        (
            {
                "schema_version": "1",
                "participants": [
                    {"runtime": "c", "session_locality": "sideways", "reachable_via": []}
                ],
                "channels": [],
            },
            "unknown locality",
        ),
        (
            {
                "schema_version": "1",
                "participants": [],
                "channels": [{"id": "x", "status": "maybe"}],
            },
            "unknown status",
        ),
    ],
)
def test_pr50r2_malformed_declaration_is_a_stable_error(tmp_path: Path, payload, reason) -> None:
    """Malformed repository input must produce a finding, never a traceback."""
    repo = _repo(tmp_path)
    _write_raw(repo, payload)

    problems = inventory_problems(load_inventory(repo))

    assert any(code == "channels-declaration-invalid" for _, code, _ in problems), reason


def test_pr50r2_reachable_via_int_does_not_crash(tmp_path: Path) -> None:
    """The exact reported repro: `reachable_via: 1` raised TypeError."""
    repo = _repo(tmp_path)
    _write_raw(
        repo,
        {
            "schema_version": "1",
            "participants": [
                {"runtime": "claude", "session_locality": "local", "reachable_via": 1}
            ],
            "channels": [],
        },
    )

    problems = inventory_problems(load_inventory(repo))

    assert ("error", "channels-declaration-invalid") in [(s, c) for s, c, _ in problems]


def test_pr50r2_reachable_via_string_is_not_split_into_characters(tmp_path: Path) -> None:
    """A bare string used to be iterated, inventing one channel per letter."""
    repo = _repo(tmp_path)
    _write_raw(
        repo,
        {
            "schema_version": "1",
            "participants": [
                {"runtime": "claude", "session_locality": "local", "reachable_via": "abc"}
            ],
            "channels": [],
        },
    )

    problems = inventory_problems(load_inventory(repo))

    assert not any(code == "channels-unknown-reference" for _, code, _ in problems)
    assert any(code == "channels-declaration-invalid" for _, code, _ in problems)


@pytest.mark.parametrize("key", ["participants", "channels"])
def test_pr50r2_duplicate_ids_are_rejected(tmp_path: Path, key) -> None:
    repo = _repo(tmp_path)
    entry = (
        {"runtime": "claude", "session_locality": "local", "reachable_via": []}
        if key == "participants"
        else {"id": "dup", "status": "live"}
    )
    payload = {"schema_version": "1", "participants": [], "channels": []}
    payload[key] = [entry, dict(entry)]
    _write_raw(repo, payload)

    assert any(
        code == "channels-duplicate-id" for _, code, _ in inventory_problems(load_inventory(repo))
    )


def test_pr50r2_corrupt_task_is_an_error_not_an_absence(tmp_path: Path) -> None:
    """A damaged carrier could hide a runtime from the very cross-check this
    module performs. The first revision skipped it and a test blessed that."""
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude")
    (repo / ".agents" / "tasks" / "0002.json").write_text("{broken")

    problems = inventory_problems(load_inventory(repo))

    assert ("error", "channels-ledger-unreadable") in [(s, c) for s, c, _ in problems]


def test_pr50r2_live_channel_without_its_evidence_is_an_error(tmp_path: Path) -> None:
    """`status: live` is a claim. When the repository can check it, it must."""
    repo = _repo(tmp_path)
    _write_raw(
        repo,
        {
            "schema_version": "1",
            "participants": [],
            "channels": [{"id": "x", "status": "live", "how": "", "evidence_path": ".agents/nope"}],
        },
    )

    assert ("error", "channels-evidence-missing") in [
        (s, c) for s, c, _ in inventory_problems(load_inventory(repo))
    ]


def test_pr50r2_unverifiable_channel_is_labelled_not_asserted(tmp_path: Path) -> None:
    """No evidence path means 'cannot check offline', which must be rendered
    as unverified rather than silently reported as confirmation."""
    repo = _repo(tmp_path)
    _write_raw(
        repo,
        {
            "schema_version": "1",
            "participants": [],
            "channels": [{"id": "x", "status": "live", "how": "h", "evidence_path": None}],
        },
    )
    inventory = load_inventory(repo)

    assert inventory.observed["x"] is None
    assert "not verifiable offline" in render_inventory(inventory)
    assert inventory_problems(inventory) == []


# --- PR50 round 3: schema authority and carrier safety ----------------------
#
# Two HIGH findings. Every malformed value below either crashed the checker with
# an uncaught TypeError or produced no finding at all, and every carrier below
# either hung a mandatory check forever or read content from outside the repo.


@pytest.mark.parametrize("bad", [[], {}, 0, None, "elsewhere"])
def test_pr50r3_unhashable_locality_is_a_finding_not_a_crash(tmp_path: Path, bad) -> None:
    # `bad not in frozenset(...)` raises TypeError for a list or dict, so the
    # check aborted rather than reporting. It must be a finding for every type.
    repo = _repo(tmp_path)
    participant = _participant("claude", "local", ["c"])
    participant["session_locality"] = bad
    _declare(repo, [participant], [{"id": "c", "status": "live"}])
    problems = inventory_problems(load_inventory(repo))
    assert ("error", "channels-declaration-invalid") in _codes(problems)


@pytest.mark.parametrize("bad", [[], {}, 0, None, "sometimes"])
def test_pr50r3_unhashable_status_is_a_finding_not_a_crash(tmp_path: Path, bad) -> None:
    repo = _repo(tmp_path)
    _declare(repo, [_participant("claude", "local", ["c"])], [{"id": "c", "status": bad}])
    problems = inventory_problems(load_inventory(repo))
    assert ("error", "channels-declaration-invalid") in _codes(problems)


def test_pr50r3_declaration_missing_required_sections_is_a_finding(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write_raw(repo, {"schema_version": "1"})
    problems = inventory_problems(load_inventory(repo))
    assert ("error", "channels-declaration-invalid") in _codes(problems)


def test_pr50r3_participant_missing_reachable_via_is_a_finding(tmp_path: Path) -> None:
    # reachable_via defaulted to [] on absence, so an incomplete participant
    # was silently accepted as reachable via nothing.
    repo = _repo(tmp_path)
    participant = _participant("claude", "local", ["c"])
    del participant["reachable_via"]
    _declare(repo, [participant], [{"id": "c", "status": "live"}])
    assert ("error", "channels-declaration-invalid") in _codes(
        inventory_problems(load_inventory(repo))
    )


@pytest.mark.parametrize("field,bad", [("agent", []), ("note", {}), ("posts_as", "x-bot")])
def test_pr50r3_wrong_type_or_forbidden_key_is_a_finding(tmp_path: Path, field, bad) -> None:
    # agent/note were coerced with str(), turning [] into "[]"; posts_as is
    # forbidden by additionalProperties and was never checked at all.
    repo = _repo(tmp_path)
    participant = _participant("claude", "local", ["c"])
    participant[field] = bad
    _declare(repo, [participant], [{"id": "c", "status": "live"}])
    assert ("error", "channels-declaration-invalid") in _codes(
        inventory_problems(load_inventory(repo))
    )


def test_pr50r3_embedded_schema_matches_the_dogfooded_copy() -> None:
    # The enforced schema is embedded so a declaration cannot certify itself.
    # This pins the repository's own copy to it so the two cannot drift.
    from agentic_task.channels import CHANNELS_SCHEMA

    shipped = json.loads(Path(".agents/channels.schema.json").read_text())
    shipped.pop("$id", None)
    assert shipped == CHANNELS_SCHEMA


def test_pr50r3_fifo_task_carrier_does_not_hang_and_is_corrupt(tmp_path: Path) -> None:
    # This blocked load_inventory() forever: a mandatory check that never
    # returns cannot be completed, which is worse than one that fails.
    import os

    repo = _repo(tmp_path)
    os.mkfifo(repo / ".agents" / "tasks" / "0001.json")
    inventory = load_inventory(repo)
    assert inventory.corrupt_tasks == ("0001.json",)
    assert ("error", "channels-ledger-unreadable") in _codes(inventory_problems(inventory))


def test_pr50r3_symlinked_task_carrier_is_not_followed(tmp_path: Path) -> None:
    # A symlink to an external fixture supplied a runtime that looked derived
    # from this repository.
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"runtime": "smuggled", "updated_at": "2026-01-01T00:00:00Z"}))
    repo = _repo(tmp_path)
    (repo / ".agents" / "tasks" / "0001.json").symlink_to(outside)
    inventory = load_inventory(repo)
    assert "smuggled" not in inventory.ledger_runtimes
    assert inventory.corrupt_tasks == ("0001.json",)


def test_pr50r3_oversized_task_carrier_is_corrupt_not_read(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".agents" / "tasks" / "0001.json").write_text(" " * (64 * 1024 + 10))
    assert load_inventory(repo).corrupt_tasks == ("0001.json",)


def test_pr50r3_unsafe_declaration_is_invalid_not_missing(tmp_path: Path) -> None:
    # is_file() follows symlinks and is False for a FIFO, so an unsafe carrier
    # was reported as an absence a reader is invited to fix by writing the file.
    import os

    repo = _repo(tmp_path)
    os.mkfifo(repo / ".agents" / "channels.json")
    inventory = load_inventory(repo)
    assert inventory.declared is True
    assert ("error", "channels-declaration-unreadable") in _codes(inventory_problems(inventory))


def test_pr50r3_dangling_symlink_declaration_is_invalid_not_missing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".agents" / "channels.json").symlink_to(tmp_path / "nowhere.json")
    inventory = load_inventory(repo)
    assert inventory.declared is True
    assert ("error", "channels-declaration-unreadable") in _codes(inventory_problems(inventory))


@pytest.mark.parametrize("escaping", ["/etc/hosts", "../outside.txt", "a/../../outside.txt"])
def test_pr50r3_escaping_evidence_path_is_a_finding_never_an_observation(
    tmp_path: Path, escaping: str
) -> None:
    # `repo / "/etc/hosts"` is `/etc/hosts`: the path escaped and its existence
    # was then reported as repository-derived evidence.
    (tmp_path / "outside.txt").write_text("x")
    repo = _repo(tmp_path)
    _declare(
        repo,
        [_participant("claude", "local", ["c"])],
        [{"id": "c", "status": "live", "evidence_path": escaping}],
    )
    inventory = load_inventory(repo)
    assert inventory.observed.get("c") is not True
    assert ("error", "channels-declaration-invalid") in _codes(inventory_problems(inventory))


# --- PR50 round 4: parent-directory symlinks, task schema, depth, controls --
#
# O_NOFOLLOW on the leaf only left a symlinked parent directory able to import
# external bytes; a task carrier's runtime was derived without validating the
# carrier; deeply nested JSON crashed the parser; and repository strings reached
# the terminal verbatim. Each below reproduced one of those.


def test_pr50r4_symlinked_tasks_dir_is_unreadable_not_imported(tmp_path: Path) -> None:
    # A symlinked .agents/tasks pointed at an external fixture; the leaf-only
    # no-follow read then imported `runtime: smuggled` as if derived here.
    external = tmp_path / "external_tasks"
    external.mkdir()
    (external / "0001.json").write_text(
        json.dumps({"runtime": "smuggled", "updated_at": "2026-01-01T00:00:00Z"})
    )
    repo = tmp_path / "demo"
    (repo / ".agents").mkdir(parents=True)
    (repo / ".agents" / "tasks").symlink_to(external, target_is_directory=True)

    inventory = load_inventory(repo)

    assert "smuggled" not in inventory.ledger_runtimes
    assert ".agents/tasks" in inventory.corrupt_tasks
    assert ("error", "channels-ledger-unreadable") in _codes(inventory_problems(inventory))


def test_pr50r4_symlinked_agents_dir_does_not_import_external_declaration(
    tmp_path: Path,
) -> None:
    # A symlinked .agents served an external channels.json; the leaf-only
    # no-follow read accepted it as this repository's declaration.
    external = tmp_path / "external_agents"
    (external / "tasks").mkdir(parents=True)
    (external / "channels.json").write_text(
        json.dumps({"schema_version": "1", "participants": [], "channels": []})
    )
    repo = tmp_path / "demo"
    repo.mkdir()
    (repo / ".agents").symlink_to(external, target_is_directory=True)

    inventory = load_inventory(repo)

    # The external declaration is never adopted: the symlinked .agents is an
    # unreadable carrier, and its tasks are equally unreachable.
    assert ("error", "channels-declaration-unreadable") in _codes(inventory_problems(inventory))


@pytest.mark.parametrize(
    "payload",
    [
        {"runtime": "smuggled"},
        {"status": "claimed", "runtime": None},
    ],
)
def test_pr50r4_schema_invalid_task_is_unreadable_not_runtime_evidence(
    tmp_path: Path, payload
) -> None:
    # `{"runtime": "smuggled"}` must not fabricate claimed work, and
    # `{"status": "claimed", "runtime": null}` must not silently erase it:
    # both fail the authoritative task schema and become unreadable carriers.
    repo = _repo(tmp_path)
    (repo / ".agents" / "tasks" / "0001.json").write_text(json.dumps(payload))

    inventory = load_inventory(repo)

    assert "smuggled" not in inventory.ledger_runtimes
    assert inventory.corrupt_tasks == ("0001.json",)
    assert ("error", "channels-ledger-unreadable") in _codes(inventory_problems(inventory))


def test_pr50r4_corrupt_task_filename_cannot_inject_terminal_controls(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    malicious = "evil\nFAKE PASS\x1b[2J.json"
    (repo / ".agents" / "tasks" / malicious).write_text("{broken")

    messages = " ".join(message for _, _, message in inventory_problems(load_inventory(repo)))

    assert "\n" not in messages
    assert "\x1b" not in messages
    assert "\\nFAKE PASS\\x1b[2J.json" in messages


def test_pr50r4_schema_valid_task_still_derives_runtime(tmp_path: Path) -> None:
    # The counterexample: a fully schema-valid carrier is derived as before.
    repo = _repo(tmp_path)
    (repo / ".agents" / "tasks" / "0001.json").write_text(
        json.dumps(
            {
                "id": "0001",
                "subject": "s",
                "status": "completed",
                "claimed_by": "te-claude",
                "runtime": "claude",
                "claimed_at": "2026-09-01T10:00:00Z",
                "completed_at": "2026-09-01T11:00:00Z",
                "created_at": "2026-09-01T09:00:00Z",
                "updated_at": "2026-09-01T11:00:00Z",
            }
        )
    )

    inventory = load_inventory(repo)

    assert inventory.ledger_runtimes == ("claude",)
    assert inventory.corrupt_tasks == ()


def test_pr50r4_deeply_nested_declaration_is_unreadable_not_a_crash(tmp_path: Path) -> None:
    # json.loads raises RecursionError on this depth on Python 3.11. Newer
    # parsers may accept the nesting and let the schema reject the resulting
    # array instead; either result must be a stable declaration finding rather
    # than an uncaught crash.
    repo = _repo(tmp_path)
    deep = "[" * 5_000 + "]" * 5_000
    (repo / ".agents" / "channels.json").write_text(deep)

    assert _codes(inventory_problems(load_inventory(repo))) in (
        [("error", "channels-declaration-unreadable")],
        [("error", "channels-declaration-invalid")],
    )


def test_pr50r4_deeply_nested_task_is_unreadable_not_a_crash(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _task(repo, "0001", "claude")
    (repo / ".agents" / "tasks" / "0002.json").write_text("[" * 5_000 + "]" * 5_000)

    inventory = load_inventory(repo)

    assert inventory.ledger_runtimes == ("claude",)
    assert ("error", "channels-ledger-unreadable") in _codes(inventory_problems(inventory))


@pytest.mark.parametrize("ctrl", ["\n", "\r", "\x1b[31m", "\x00", "\x9b"])
def test_pr50r4_control_chars_cannot_forge_lines_or_escape(tmp_path: Path, ctrl) -> None:
    # A newline forges a second physical line; an ESC/C1 byte smuggles an ANSI
    # sequence. Neither may reach the terminal or add a line to the render.
    repo = _repo(tmp_path)
    _task(repo, "0001", "codex", "2026-09-02T10:00:00Z")
    channel = {"id": "github-pr-comment", "status": "live", "how": f"gh{ctrl}evil", "note": ""}
    _declare(repo, [_participant("codex", "hosted", ["github-pr-comment"])], [channel])

    rendered = render_inventory(load_inventory(repo))

    for line in rendered.splitlines():
        for ch in line:
            assert ord(ch) not in (
                frozenset(range(0x00, 0x20)) | {0x7F} | frozenset(range(0x80, 0xA0))
            )
    assert "\x1b" not in rendered


def test_pr50r4_control_char_in_task_stamp_is_flattened_in_render(tmp_path: Path) -> None:
    # last_activity is derived from task carriers, which the channels schema
    # does not govern, so the render is the only chokepoint for this value.
    inventory = Inventory(
        participants=(
            Participant(
                runtime="codex",
                agent="te-codex",
                session_locality="local",
                reachable_via=(),
                note="",
            ),
        ),
        ledger_runtimes=("codex",),
        last_activity={"codex": "2026-09-02T10:00:00Z\x1b[31mevil"},
    )
    rendered = render_inventory(inventory)

    assert "\x1b" not in rendered
    assert "\n\x1b" not in rendered


def test_pr50r4_unicode_separators_and_surrogates_are_terminal_safe(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    channel = {
        "id": "github-pr-comment",
        "status": "live",
        "how": "gh\u2028forged\u2029line\ud800",
        "note": "",
    }
    _declare(repo, [_participant("codex", "hosted", ["github-pr-comment"])], [channel])

    rendered = render_inventory(load_inventory(repo))

    assert "\u2028" not in rendered
    assert "\u2029" not in rendered
    assert "\ud800" not in rendered
    assert rendered.encode("utf-8")


@pytest.mark.parametrize("vacuous", ["", " ", ".", ".agents"])
def test_pr50r4_vacuous_evidence_path_is_not_positive_evidence(tmp_path: Path, vacuous) -> None:
    # "", ".", and a bare ".agents" always exist and prove nothing about a
    # specific route; each must be a finding, never a positive observation.
    repo = _repo(tmp_path)
    (repo / ".agents").mkdir(exist_ok=True)
    _declare(
        repo,
        [_participant("claude", "local", ["c"])],
        [{"id": "c", "status": "live", "evidence_path": vacuous}],
    )

    inventory = load_inventory(repo)

    assert inventory.observed.get("c") is not True
    assert ("error", "channels-declaration-invalid") in _codes(inventory_problems(inventory))


def test_pr50r4_agents_tasks_directory_is_a_valid_carrier(tmp_path: Path) -> None:
    # The dogfooded ".agents/tasks" directory carrier must remain legitimate.
    repo = _repo(tmp_path)
    _declare(
        repo,
        [_participant("claude", "local", ["c"])],
        [{"id": "c", "status": "live", "evidence_path": ".agents/tasks"}],
    )

    inventory = load_inventory(repo)

    assert inventory.observed.get("c") is True
    assert inventory_problems(inventory) == []
