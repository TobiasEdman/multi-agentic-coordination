"""The people roster (human collaboration plan, HC-F7).

``.agents/people.json`` lists the people who review and approve in a
repository. Like ``.agents/review-dispatch.json`` it is authority only on the
protected base: :func:`load_roster` reads it at a base commit from the object
store, never from the working tree, so a pull request that edits the roster
cannot change the rule its own landing is judged by.

The strict parser is :func:`agentic_task.comms_protocol.parse_roster`, shared
with the merge gate. The JSON schema beside the file is checked too, so the
documented shape and the enforced shape cannot drift apart silently.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Callable, Optional

from jsonschema import Draft202012Validator, ValidationError

from agentic_task import comms_protocol as cp
from agentic_task.review_dispatch import git_show, load_declaration, vendor_probe

ROSTER_PATH = cp.PEOPLE_PATH
ROSTER_SCHEMA_PATH = ".agents/people.schema.json"

Reader = Callable[[Path, str, str], Optional[bytes]]


class RosterError(Exception):
    """A roster that is present but cannot be used; never read as absent."""


def validate_roster(raw: bytes, schema_bytes: bytes) -> cp.Roster:
    """Both checks, schema first: the documented shape, then the gate's parser."""
    try:
        schema = json.loads(schema_bytes.decode("utf-8"))
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise RosterError(f"roster or its schema is not valid JSON: {error}") from None
    try:
        Draft202012Validator(schema).validate(document)
    except ValidationError as error:
        raise RosterError(f"roster fails its schema: {error.message}") from None
    try:
        return cp.parse_roster(raw)
    except cp.ProtocolError as error:
        raise RosterError(str(error)) from None


def load_roster(repo_root: Path, base_sha: str, *, reader: Reader = git_show) -> cp.Roster | None:
    """The roster on the protected base commit, validated, or None when absent.

    ``base_sha`` must be the protected base the decision is about; the
    working tree and the pull request's head are never consulted.
    """
    raw = reader(repo_root, base_sha, ROSTER_PATH)
    if raw is None:
        return None
    schema = reader(repo_root, base_sha, ROSTER_SCHEMA_PATH)
    if schema is None:
        raise RosterError(f"{ROSTER_PATH} is present on the base but {ROSTER_SCHEMA_PATH} is not")
    return validate_roster(raw, schema)


def load_vendor_count(
    repo_root: Path,
    base_sha: str,
    *,
    reader: Reader = git_show,
    path: Optional[str] = None,
    which: Callable[..., Optional[str]] = shutil.which,
) -> int:
    """V for this session: the vendors declared in ``.agents/review-dispatch.json``
    at ``base_sha`` whose command is on the session's PATH, minus those
    declared unavailable. 0 when the base declares none. A malformed
    declaration raises rather than reading as zero vendors. Nothing is run;
    presence is ``shutil.which`` only.
    """
    declaration = load_declaration(repo_root, base_sha, reader=reader)
    return vendor_probe(declaration, path=path, which=which)["V"]


def load_people_rule(
    repo_root: Path,
    base_sha: str,
    *,
    reader: Reader = git_show,
    path: Optional[str] = None,
    which: Callable[..., Optional[str]] = shutil.which,
) -> cp.PeopleRule:
    """P, V and the tier on the protected base, for a service that decides
    independence (``approval.ApprovalEngine(people_rule=...)``). V is this
    session's probe."""
    roster = load_roster(repo_root, base_sha, reader=reader)
    return cp.PeopleRule(
        people=0 if roster is None else roster.size,
        vendors=load_vendor_count(repo_root, base_sha, reader=reader, path=path, which=which),
        tier=cp.cooperation_tier(reader(repo_root, base_sha, cp.TIER_PATH)),
    )


def roster_problems(repo: Path) -> list[tuple[str, str, str]]:
    """Doctor findings for the roster in a checkout: (severity, code, message).

    Doctor is offline and reads the checkout. The gate reads the protected
    base; a valid file here only shows the next base will be usable.
    """
    path = repo / ROSTER_PATH
    schema_path = repo / ROSTER_SCHEMA_PATH
    if not path.exists():
        return []
    if not schema_path.is_file():
        return [("error", "people-schema-missing", f"{ROSTER_PATH} exists without {ROSTER_SCHEMA_PATH}")]
    try:
        roster = validate_roster(path.read_bytes(), schema_path.read_bytes())
    except (RosterError, OSError) as error:
        return [("error", "people-invalid", f"{ROSTER_PATH}: {error}")]
    unbindable = [person.login for person in roster.people if person.binding != "confirm"]
    problems: list[tuple[str, str, str]] = []
    if roster.size >= 2 and unbindable:
        problems.append((
            "warning", "people-binding-unsupported",
            f"{', '.join(unbindable)} use the claim binding, which the gate does not support yet: "
            "with two or more people on the roster their pull requests cannot land",
        ))
    return problems
