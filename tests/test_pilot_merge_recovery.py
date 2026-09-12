"""Production process wiring for the read-only merge observer."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from agentic_task import pilot_merge_recovery, pilot_service as pilot
from agentic_task.github_app import BoundedGitHubSender
from agentic_task.merge_recovery import MergeRecoveryConfig


def config(**changes):
    value = MergeRecoveryConfig(
        project_id=pilot.EXPECTED_PROJECT_ID,
        service_identity=pilot.EXPECTED_SERVICE_IDENTITY,
        owner=pilot.EXPECTED_GITHUB_OWNER,
        repository=pilot.EXPECTED_GITHUB_REPOSITORY,
        repository_id=int(pilot.EXPECTED_GIT_HOST_REPOSITORY_ID),
        repository_node_id="R_exampleConsumerPilot",
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        integration_app_id=4242,
        authorized_after="2026-09-11T00:00:00Z",
        enabled=True,
    )
    return replace(value, **changes)


def keys(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "observer.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    return {
        "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE": str(path),
        "AGENTIC_GITHUB_APP_ID": "4242",
        "AGENTIC_GITHUB_INSTALLATION_ID": "101",
    }


class Cursor:
    def __init__(self, value):
        self.value = value

    def execute(self, query, params=()):
        assert "merge_recovery_projects" in query

    def fetchone(self):
        return (asdict(self.value),) if self.value is not None else None


class Store:
    def __init__(self, value):
        self.value = value

    @contextmanager
    def transaction(self):
        yield Cursor(self.value)


def test_builder_creates_only_read_only_observer_profile(tmp_path) -> None:
    dispatcher = pilot_merge_recovery.build_dispatcher(
        keys(tmp_path), Store(config()), object(), lambda: {}
    )
    try:
        assert dispatcher.gateway.transport._access_profile == "merge-observer"
        assert isinstance(dispatcher.gateway.transport._sender, BoundedGitHubSender)
        assert not hasattr(dispatcher.gateway, "merge")
        assert dispatcher.registry.project == pilot.EXPECTED_PROJECT_ID
    finally:
        dispatcher.gateway.transport.close()


@pytest.mark.parametrize(
    "value",
    [None, config(enabled=False), config(repository="another-repository")],
)
def test_builder_requires_exact_owner_provisioned_binding(tmp_path, value) -> None:
    with pytest.raises(pilot.ConfigurationError):
        pilot_merge_recovery.build_dispatcher(keys(tmp_path), Store(value), object(), lambda: {})


def test_entrypoint_dispatches_without_starting_http_or_models(monkeypatch) -> None:
    marker = object()
    seen = []
    monkeypatch.setenv("AGENTIC_PROCESS_MODE", "dispatch-merges")
    monkeypatch.setattr(
        pilot,
        "build_application",
        lambda _env: SimpleNamespace(merge_recovery_dispatcher=marker),
    )
    monkeypatch.setattr(
        pilot_merge_recovery,
        "run",
        lambda dispatcher: seen.append(dispatcher) or 0,
    )

    assert pilot.main() == 0
    assert seen == [marker]


@pytest.mark.parametrize("fails", [False, True])
def test_process_closes_observer_transport_on_exit(fails) -> None:
    import signal

    closed = []

    def cycle():
        if fails:
            raise RuntimeError("private database detail")
        return False

    dispatcher = SimpleNamespace(
        once=cycle,
        gateway=SimpleNamespace(transport=SimpleNamespace(close=lambda: closed.append(True))),
    )
    before = signal.getsignal(signal.SIGTERM)

    assert pilot_merge_recovery.run(dispatcher, once=True) == (1 if fails else 0)
    assert closed == [True]
    assert signal.getsignal(signal.SIGTERM) == before
