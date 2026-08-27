from __future__ import annotations

import pytest

from agentic_task.auth import (
    ISSUED_AT_LEEWAY_SECONDS,
    CredentialError,
    CredentialIssuer,
    CredentialVerifier,
)


KEY = b"pilot-test-signing-key-with-at-least-32-bytes"
ORGANIZATION_ID = "pilot-org"
PROJECT_ID = "example-consumer-pilot"


def _token(now: list[float], **overrides: object) -> str:
    args: dict[str, object] = {
        "organization_id": ORGANIZATION_ID,
        "project_id": PROJECT_ID,
        "human_principal_id": "human-tobias",
        "agent_principal_id": "agent-codex-1",
        "delegation_root_id": "root-codex-1",
        "session_id": "session-1",
        "roles": ["proposer"],
        "credential_id": "credential-1",
    }
    args.update(overrides)
    return CredentialIssuer(KEY, clock=lambda: now[0]).issue(**args)  # type: ignore[arg-type]


def test_valid_credential_is_project_role_and_session_scoped() -> None:
    now = [1000.0]
    token = _token(now)
    claims = CredentialVerifier(KEY, clock=lambda: now[0]).verify(
        token,
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        required_role="proposer",
        session_id="session-1",
    )
    assert claims.agent_principal_id == "agent-codex-1"
    assert claims.human_principal_id == "human-tobias"


@pytest.mark.parametrize("mutation", ["signature", "project", "role", "session"])
def test_scope_and_integrity_fail_closed(mutation: str) -> None:
    now = [1000.0]
    token = _token(now)
    project, role, session = "example-consumer-pilot", "proposer", "session-1"
    if mutation == "signature":
        token = token[:-1] + ("A" if token[-1] != "A" else "B")
    elif mutation == "project":
        project = "other-project"
    elif mutation == "role":
        role = "integration"
    else:
        session = "other-session"
    with pytest.raises(CredentialError):
        CredentialVerifier(KEY, clock=lambda: now[0]).verify(
            token,
            organization_id=ORGANIZATION_ID,
            project_id=project,
            required_role=role,
            session_id=session,
        )


def test_expiry_and_revocation_apply_on_next_request() -> None:
    now = [1000.0]
    token = _token(now, ttl_seconds=10)
    revoked: set[str] = set()
    verifier = CredentialVerifier(KEY, clock=lambda: now[0], is_revoked=revoked.__contains__)
    assert (
        verifier.verify(token, organization_id=ORGANIZATION_ID, project_id=PROJECT_ID).credential_id
        == "credential-1"
    )
    revoked.add("credential-1")
    with pytest.raises(CredentialError, match="revoked"):
        verifier.verify(token, organization_id=ORGANIZATION_ID, project_id=PROJECT_ID)
    revoked.clear()
    now[0] = 1010.0
    with pytest.raises(CredentialError, match="expired"):
        verifier.verify(token, organization_id=ORGANIZATION_ID, project_id=PROJECT_ID)


@pytest.mark.parametrize("ttl", [True, 0, 3601])
def test_ttl_is_short_lived(ttl: object) -> None:
    now = [1000.0]
    with pytest.raises(ValueError):
        _token(now, ttl_seconds=ttl)


def test_assignment_credential_carries_exact_submission_scope() -> None:
    now = [1000.0]
    token = _token(
        now,
        submission_id="submission-1",
        assignment_id="assignment-1",
        roles=["correctness"],
    )

    claims = CredentialVerifier(KEY, clock=lambda: now[0]).verify(
        token,
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        required_role="correctness",
    )

    assert claims.submission_id == "submission-1"
    assert claims.assignment_id == "assignment-1"


def test_partial_assignment_scope_is_rejected() -> None:
    now = [1000.0]
    with pytest.raises(ValueError, match="scoped together"):
        _token(now, submission_id="submission-1")


def test_credential_is_exactly_scoped_to_organization() -> None:
    now = [1000.0]
    token = _token(now)

    with pytest.raises(CredentialError, match="another organization"):
        CredentialVerifier(KEY, clock=lambda: now[0]).verify(
            token,
            organization_id="foreign-org",
            project_id=PROJECT_ID,
        )


def test_issuer_clock_slightly_ahead_of_verifier_is_tolerated() -> None:
    # Credentials are minted from the database clock and verified against
    # the service host clock; small positive skew must not reject them.
    now = [1000.0]
    token = _token(now)
    verifier = CredentialVerifier(KEY, clock=lambda: now[0] - ISSUED_AT_LEEWAY_SECONDS)
    claims = verifier.verify(
        token, organization_id=ORGANIZATION_ID, project_id=PROJECT_ID
    )
    assert claims.credential_id == "credential-1"


def test_issuer_clock_beyond_leeway_is_rejected() -> None:
    now = [1000.0]
    token = _token(now)
    verifier = CredentialVerifier(
        KEY, clock=lambda: now[0] - ISSUED_AT_LEEWAY_SECONDS - 1
    )
    with pytest.raises(CredentialError, match="invalid credential lifetime"):
        verifier.verify(token, organization_id=ORGANIZATION_ID, project_id=PROJECT_ID)
