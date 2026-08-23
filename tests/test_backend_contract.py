from agentic_task.backend import CoordinationBackend, PROTOCOL_VERSION


def test_protocol_version_is_explicit() -> None:
    assert PROTOCOL_VERSION == "1.0"


def test_backend_contract_lists_every_canonical_operation() -> None:
    expected = {
        "start_session", "heartbeat", "stop_session", "claim", "authorize_write",
        "renew", "release", "takeover", "send_message", "read_messages",
        "create_handoff", "submit_change", "record_review", "adjudicate",
        "authorize_merge", "record_merge", "authorize_revert", "audit_query",
        "assignment_next", "assignment_accept", "approval_status", "capabilities",
    }
    assert expected <= set(CoordinationBackend.__dict__)
