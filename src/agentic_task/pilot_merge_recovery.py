"""Read-only GitHub observer process for durable merge outcome recovery."""

from __future__ import annotations

import signal
import sys
from threading import Event
from typing import Any, Callable, Mapping

from agentic_task.github_app import GitHubAppTransport
from agentic_task.github_integration import (
    GitHubIntegration,
    HistoricalMergeObservation,
    HistoricalMergeSubject,
)
from agentic_task.merge_recovery import MergeRecoveryDispatcher, MergeRecoveryRegistry


class PilotMergeObserver:
    """Expose only historical GET/GraphQL observation to the dispatcher."""

    def __init__(self, integration: GitHubIntegration, config: Any, transport: Any) -> None:
        self.integration = integration
        self.config = config
        self.transport = transport

    def observe_merge(
        self,
        *,
        project_id: str,
        subject: HistoricalMergeSubject,
        guard: Callable[[], None],
    ) -> HistoricalMergeObservation:
        expected = self.config.subject(
            {
                "authorization": {
                    "head_sha": subject.head_sha,
                    "target_sha": subject.target_sha,
                    "prospective_merge_sha": subject.merge_commit_sha,
                    "prospective_tree_sha": subject.merge_tree_sha,
                    "pull_request_number": subject.pull_request_number,
                    "pull_request_node_id": subject.pull_request_node_id,
                },
                "submission": {
                    "repository_id": project_id,
                    "target_branch": subject.target_branch,
                },
            }
        )
        if project_id != self.config.project_id or subject != expected:
            raise ValueError("historical merge subject is outside the pilot scope")
        observed = self.integration.observe_merge(subject, guard=guard)
        if observed.subject != subject:
            raise ValueError("historical merge observation changed the committed subject")
        return observed


def build_dispatcher(
    environment: Mapping[str, str],
    store: Any,
    backend: Any,
    resolve_policy: Any,
) -> MergeRecoveryDispatcher:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

    from agentic_task.pilot_service import (
        ConfigurationError,
        EXPECTED_GITHUB_OWNER,
        EXPECTED_GITHUB_REPOSITORY,
        EXPECTED_GIT_HOST_REPOSITORY_ID,
        EXPECTED_PROJECT_ID,
        EXPECTED_SERVICE_IDENTITY,
        EXPECTED_TARGET_BRANCH,
        GOVERNANCE_CHECK,
        ISOLATED_VERIFICATION_CHECK,
        REQUIRED_GITHUB_CHECK_APPS,
        _positive_integer,
        _read_secret,
    )

    registry = MergeRecoveryRegistry(store, EXPECTED_PROJECT_ID)
    with store.transaction() as cursor:
        config = registry.config(cursor)
    if config is None or not config.enabled:
        raise ConfigurationError("merge recovery requires owner-provisioned activation")
    app_id = _positive_integer(environment, "AGENTIC_GITHUB_APP_ID")
    if (
        config.project_id != EXPECTED_PROJECT_ID
        or config.service_identity != EXPECTED_SERVICE_IDENTITY
        or config.owner != EXPECTED_GITHUB_OWNER
        or config.repository != EXPECTED_GITHUB_REPOSITORY
        or str(config.repository_id) != EXPECTED_GIT_HOST_REPOSITORY_ID
        or config.target_branch != EXPECTED_TARGET_BRANCH
        or config.integration_app_id != app_id
    ):
        raise ConfigurationError("merge recovery differs from the registered pilot")
    key = _read_secret(environment, "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", minimum_bytes=256)
    try:
        parsed = serialization.load_pem_private_key(key, password=None)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("merge observer requires a valid RSA PEM key") from exc
    if not isinstance(parsed, RSAPrivateKey):
        raise ConfigurationError("merge observer requires an RSA key")
    transport = GitHubAppTransport(
        owner=config.owner,
        repository=config.repository,
        repository_id=config.repository_id,
        protected_branch=config.target_branch,
        app_id=app_id,
        installation_id=_positive_integer(environment, "AGENTIC_GITHUB_INSTALLATION_ID"),
        private_key_pem=key,
        access_profile="merge-observer",
    )
    observer = PilotMergeObserver(
        GitHubIntegration(
            transport,
            required_check_apps=REQUIRED_GITHUB_CHECK_APPS,
            integration_app_id=app_id,
            governance_check=GOVERNANCE_CHECK,
            isolated_verification_check=ISOLATED_VERIFICATION_CHECK,
        ),
        config,
        transport,
    )
    return MergeRecoveryDispatcher(registry, backend, observer, resolve_policy)


def run(dispatcher: MergeRecoveryDispatcher, *, once: bool = False) -> int:
    """Run a bounded foreground observer; supervision owns restart."""

    stopped = Event()
    previous = {
        sig: signal.signal(sig, lambda *_: stopped.set()) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    dispatcher.stopped = stopped.is_set
    failures = 0
    try:
        while not stopped.is_set():
            try:
                worked = dispatcher.once()
                failures = 0
            except Exception as exc:
                failures += 1
                print(f"merge observer cycle failed: {type(exc).__name__}", file=sys.stderr)
                if once or failures >= 3:
                    return 1
                worked = False
            if once:
                return 0
            stopped.wait(0.1 if worked else 5.0)
        return 0
    finally:
        dispatcher.gateway.transport.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
