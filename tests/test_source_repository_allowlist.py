"""The release source check admits exactly two repository names."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_task import verified_toolchain as toolchain

CANONICAL = "https://github.com/TobiasEdman/multi-agentic-coordination.git"
PREDECESSOR = "https://github.com/TobiasEdman/multi-agentic.git"
SHIPPED_LOCK = Path(toolchain.__file__).with_name("resources") / "toolchain-lock.json"


def _lock_naming(repository: str) -> bytes:
    lock = json.loads(SHIPPED_LOCK.read_bytes())
    lock["package"]["reviewed_source"]["repository"] = repository
    return json.dumps(lock).encode()


def test_source_repositories_are_exactly_the_two_names() -> None:
    assert toolchain.CANONICAL_SOURCE_REPOSITORY == CANONICAL
    assert toolchain.SOURCE_REPOSITORIES == (CANONICAL, PREDECESSOR)


@pytest.mark.parametrize("repository", [CANONICAL, PREDECESSOR])
def test_lock_naming_an_admitted_repository_loads(repository: str) -> None:
    provenance = toolchain._load_lock_provenance(_lock_naming(repository))
    assert provenance["package"]["reviewed_source"]["repository"] == repository


@pytest.mark.parametrize(
    "repository",
    [
        "https://github.com/attacker/multi-agentic.git",
        "https://github.com/attacker/multi-agentic-coordination.git",
        "https://github.com/TobiasEdman/multi-agentic-coordination-evil.git",
        "https://github.com/TobiasEdman/multi-agentic-coordination",
        "https://github.com/TobiasEdman/multi-agentic",
        "https://github.com/TobiasEdman/multi-agentic-coordination.git/",
        "https://github.com/TobiasEdman/Multi-Agentic-Coordination.git",
        "http://github.com/TobiasEdman/multi-agentic-coordination.git",
        "git@github.com:TobiasEdman/multi-agentic-coordination.git",
        "https://github.com/TobiasEdman/multi-agentic-coordination.git ",
        "",
    ],
)
def test_lock_naming_any_other_repository_is_refused(repository: str) -> None:
    with pytest.raises(toolchain.VerificationError, match="provenance is invalid"):
        toolchain._load_lock_provenance(_lock_naming(repository))
