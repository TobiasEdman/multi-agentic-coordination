"""Opt-in service process for the committed accepted-review publication queue."""

from __future__ import annotations

import signal
import sys
from threading import Event
from typing import Any, Mapping

from agentic_task.github_app import GitHubAppTransport
from agentic_task.github_effects import GitHubCommentPublisher, PostgresEffectJournal
from agentic_task.publication import PublicationDispatcher, PublicationJobs


def build_dispatcher(
    environment: Mapping[str, str], store: Any, backend: Any, resolve_policy: Any
) -> PublicationDispatcher:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
    from agentic_task.pilot_service import (
        ConfigurationError,
        EXPECTED_PROJECT_ID,
        _positive_integer,
        _read_secret,
    )

    jobs = PublicationJobs(store, EXPECTED_PROJECT_ID)
    with store.transaction() as cursor:
        config = jobs.config(cursor)
    if config is None or not config.enabled:
        raise ConfigurationError("comment publication requires owner-provisioned activation")
    if config.publisher_app_id == _positive_integer(environment, "AGENTIC_GITHUB_APP_ID"):
        raise ConfigurationError("comment publisher must be separate from integration App")
    key = _read_secret(environment, "AGENTIC_COMMENT_APP_PRIVATE_KEY_FILE", minimum_bytes=256)
    try:
        parsed = serialization.load_pem_private_key(key, password=None)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("comment publisher requires a valid RSA PEM key") from exc
    if not isinstance(parsed, RSAPrivateKey):
        raise ConfigurationError("comment publisher requires an RSA key")
    if key == _read_secret(environment, "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", minimum_bytes=256):
        raise ConfigurationError("comment publisher key must be distinct from integration key")
    transport = GitHubAppTransport(
        owner=config.owner,
        repository=config.repository,
        repository_id=config.repository_id,
        protected_branch=config.target_branch,
        app_id=config.publisher_app_id,
        installation_id=_positive_integer(environment, "AGENTIC_COMMENT_INSTALLATION_ID"),
        private_key_pem=key,
        access_profile="effect-comment",
    )

    def reject_generic(_request: Any) -> Any:
        raise RuntimeError("service publisher has no worker delivery resolver")

    return PublicationDispatcher(
        jobs,
        backend,
        GitHubCommentPublisher(
            transport,
            PostgresEffectJournal(store, reserve_guard=jobs.reserve_allowed),
            reject_generic,
        ),
        resolve_policy,
    )


def run(dispatcher: PublicationDispatcher, *, once: bool = False) -> int:
    """Single foreground process; deployment owns restart/stop, no worker launch."""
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
                # Drivers can include secrets in messages. Emit only type.
                failures += 1
                print(f"comment publisher cycle failed: {type(exc).__name__}", file=sys.stderr)
                if once or failures >= 3:
                    return 1
                worked = False
            if once:
                return 0
            stopped.wait(0.1 if worked else 5.0)
        return 0
    finally:
        dispatcher.publisher.transport.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
