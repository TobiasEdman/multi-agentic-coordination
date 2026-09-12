"""Immutable comment effects and independently committed attempt accounting.

The generic delivery resolver MUST select already committed service-owned intent and recheck
current actor, policy and source authorization. Neither a client pointer nor
uncommitted state in the calling transaction is an acceptable resolver source.
The production dispatcher uses publish_committed with typed service authority
instead; it does not authenticate as a historical worker.
The attempt journal deliberately never takes the project advisory lock: the
caller may already hold it. Only a confirmed first reservation permits POST.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Callable, Mapping, Protocol
from uuid import uuid4

from agentic_task.delivery import (
    DeliveryGatewayError,
    DeliveryObservationRequest,
    DeliverySubmissionRequest,
    ObservedDeliveryArtifact,
    SubmittedDeliveryArtifact,
)
from agentic_task.github_app import GitHubAppTransport
from agentic_task.postgres import PostgresStore


class EffectError(DeliveryGatewayError):
    pass


def canonical(value: Mapping[str, Any]) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def digest(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class CommentIntent:
    """A historical accepted-attestation notice, never a new approval."""

    project_id: str
    owner: str
    repository: str
    repository_id: int
    repository_node_id: str
    pull_request_number: int
    pull_request_node_id: str
    head_sha: str
    goal_digest: str
    attestation_id: str
    attestation_sha256: str
    publisher_app_id: int
    publisher_user_id: int
    publisher_user_node_id: str
    publisher_login: str
    content: str
    publish_before: str
    renderer_version: str = "accepted-review-notice-v1"

    def __post_init__(self) -> None:
        for field in (
            "repository_id",
            "pull_request_number",
            "publisher_app_id",
            "publisher_user_id",
        ):
            if type(getattr(self, field)) is not int or not 0 < getattr(self, field) < 10**10:
                raise EffectError("invalid_effect_intent")
        for field in ("owner", "repository"):
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", getattr(self, field)):
                raise EffectError("invalid_effect_intent")
        for field in ("project_id", "attestation_id", "publisher_login", "renderer_version"):
            value = getattr(self, field)
            if not isinstance(value, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,255}", value
            ):
                raise EffectError("invalid_effect_intent")
        for field in ("repository_node_id", "pull_request_node_id", "publisher_user_node_id"):
            value = getattr(self, field)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", value):
                raise EffectError("invalid_effect_intent")
        for field in ("head_sha", "goal_digest", "attestation_sha256"):
            pattern = r"[0-9a-f]{40}(?:[0-9a-f]{24})?" if field == "head_sha" else r"[0-9a-f]{64}"
            if not isinstance(getattr(self, field), str) or not re.fullmatch(
                pattern, getattr(self, field)
            ):
                raise EffectError("invalid_effect_intent")
        if (
            not isinstance(self.content, str)
            or not self.content.strip()
            or len(self.content.encode("utf-8")) > 48_000
            or "<!-- agentic-effect:" in self.content
            or "\x00" in self.content
        ):
            raise EffectError("invalid_effect_intent")
        try:
            expiry = datetime.fromisoformat(self.publish_before.replace("Z", "+00:00"))
            if not self.publish_before.endswith("Z") or expiry.utcoffset().total_seconds() != 0:
                raise ValueError
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise EffectError("invalid_effect_intent") from None

    @property
    def effect_id(self) -> str:
        # One publication per logical accepted attestation. Altered content,
        # target or publisher conflicts with the original reservation instead
        # of creating a fresh posting opportunity.
        return "github-comment-" + digest(
            {
                "project_id": self.project_id,
                "attestation_id": self.attestation_id,
                "kind": "github_comment",
            }
        )

    @property
    def body(self) -> str:
        return self.content + "\n\n<!-- agentic-effect:" + self.effect_id + " -->"

    @property
    def sha256(self) -> str:
        return digest(asdict(self))

    @property
    def payload(self) -> dict[str, str]:
        return {
            "pointer": "agentic-artifact://github-effects/" + self.effect_id,
            "artifact_id": self.effect_id,
            "artifact_sha": self.sha256,
            "goal_digest": self.goal_digest,
        }


@dataclass(frozen=True)
class Attempt:
    intent: CommentIntent
    fence: str
    may_post: bool
    artifact_id: str | None
    artifact_node_id: str | None
    state: str


class AttemptJournal(Protocol):
    def reserve(self, intent: CommentIntent, delivery_id: str) -> Attempt: ...
    def lookup(self, project_id: str, delivery_id: str) -> Attempt: ...
    def find(self, intent: CommentIntent) -> Attempt | None: ...
    def record(
        self, attempt: Attempt, artifact_id: str, artifact_node_id: str, *, observed: bool
    ) -> None: ...


@dataclass(frozen=True)
class PublicationAuthority:
    """Service authority supplied by a committed source/policy resolver.

    No worker credential, delegation or human identity is synthesized here.
    This is an internal capability, never deserialized from an RPC request.
    """

    project_id: str
    service_identity: str
    intent_sha256: str
    may_publish: bool

    def require(self, intent: CommentIntent, *, publish: bool) -> None:
        if (self.project_id != intent.project_id or not self.service_identity
                or self.intent_sha256 != intent.sha256 or (publish and not self.may_publish)):
            raise EffectError("publication_authority_denied")


class PostgresEffectJournal:
    """Separate commits; no project locks, lease takeover or retry-to-POST path.

    A commit exception never returns may_post, including commit-then-disconnect.
    The logical effect row and every delivery association are immutable. This
    table must never be reconstructed from a potentially rolled-back snapshot.
    """

    def __init__(self, store: PostgresStore, *, reserve_guard: Callable[[Any, CommentIntent], None] | None = None) -> None:
        self.store = store
        self.reserve_guard = reserve_guard

    @staticmethod
    def _row(row: tuple[Any, ...], *, may_post: bool = False) -> Attempt:
        value, sha, fence, state, artifact, node = row
        if isinstance(value, str):
            value = json.loads(value)
        try:
            intent = CommentIntent(**value)
        except (TypeError, ValueError) as exc:
            raise EffectError("invalid_effect_journal") from exc
        if intent.sha256 != sha:
            raise EffectError("invalid_effect_journal")
        return Attempt(intent, fence, may_post, artifact, node, state)

    def reserve(self, intent: CommentIntent, delivery_id: str) -> Attempt:
        fence = uuid4().hex
        with self.store.transaction() as cur:
            if self.reserve_guard is not None:
                self.reserve_guard(cur, intent)
            cur.execute(
                "INSERT INTO external_effect_attempts(project_id,effect_id,intent,intent_sha256,fence) "
                "VALUES (%s,%s,%s::json,%s,%s) ON CONFLICT DO NOTHING RETURNING fence",
                (
                    intent.project_id,
                    intent.effect_id,
                    canonical(asdict(intent)),
                    intent.sha256,
                    fence,
                ),
            )
            inserted = cur.fetchone() is not None
            cur.execute(
                "SELECT intent,intent_sha256,fence,state,artifact_id,artifact_node_id "
                "FROM external_effect_attempts WHERE project_id=%s AND effect_id=%s",
                (intent.project_id, intent.effect_id),
            )
            attempt = self._row(cur.fetchone(), may_post=inserted)
            if attempt.intent != intent:
                raise EffectError("effect_intent_conflict")
            cur.execute(
                "INSERT INTO external_effect_deliveries(project_id,delivery_id,effect_id) "
                "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (intent.project_id, delivery_id, intent.effect_id),
            )
            cur.execute(
                "SELECT effect_id FROM external_effect_deliveries WHERE project_id=%s AND delivery_id=%s",
                (intent.project_id, delivery_id),
            )
            if cur.fetchone()[0] != intent.effect_id:
                raise EffectError("effect_delivery_conflict")
        # Crucial: return the single-use local permit ONLY after successful commit.
        return attempt

    def find(self, intent: CommentIntent) -> Attempt | None:
        with self.store.transaction() as cur:
            cur.execute(
                "SELECT intent,intent_sha256,fence,state,artifact_id,artifact_node_id "
                "FROM external_effect_attempts WHERE project_id=%s AND effect_id=%s",
                (intent.project_id, intent.effect_id),
            )
            row = cur.fetchone()
            if row is None:
                return None
            attempt = self._row(row)
            if attempt.intent != intent:
                raise EffectError("effect_intent_conflict")
            return attempt

    def lookup(self, project_id: str, delivery_id: str) -> Attempt:
        with self.store.transaction() as cur:
            cur.execute(
                "SELECT a.intent,a.intent_sha256,a.fence,a.state,a.artifact_id,a.artifact_node_id "
                "FROM external_effect_attempts a JOIN external_effect_deliveries d "
                "ON a.project_id=d.project_id AND a.effect_id=d.effect_id "
                "WHERE d.project_id=%s AND d.delivery_id=%s",
                (project_id, delivery_id),
            )
            row = cur.fetchone()
            if row is None:
                raise EffectError("unknown_external_effect")
            return self._row(row)

    def record(
        self, attempt: Attempt, artifact_id: str, artifact_node_id: str, *, observed: bool
    ) -> None:
        intent = attempt.intent
        with self.store.transaction() as cur:
            cur.execute(
                "UPDATE external_effect_attempts SET artifact_id=%s,artifact_node_id=%s,"
                "state=CASE WHEN state='observed' OR %s THEN 'observed' ELSE 'submitted' END "
                "WHERE project_id=%s AND effect_id=%s AND fence=%s AND intent_sha256=%s "
                "AND (artifact_id IS NULL OR (artifact_id=%s AND artifact_node_id=%s)) RETURNING fence",
                (
                    artifact_id,
                    artifact_node_id,
                    observed,
                    intent.project_id,
                    intent.effect_id,
                    attempt.fence,
                    intent.sha256,
                    artifact_id,
                    artifact_node_id,
                ),
            )
            if cur.fetchone() is None:
                raise EffectError("effect_completion_conflict")


class GitHubCommentPublisher:
    """One POST per committed intent; every ambiguous path becomes read-only."""

    supported_kinds = frozenset({"github_comment"})

    def __init__(
        self,
        transport: GitHubAppTransport,
        journal: AttemptJournal,
        resolver: Callable[[DeliverySubmissionRequest], CommentIntent],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.transport, self.journal, self.resolver = transport, journal, resolver
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _target(self, intent: CommentIntent, *, fresh: bool, guard: Callable[[bool], None] | None = None) -> None:
        if guard is not None:
            guard(fresh)
        self.transport.require_effect_binding(
            owner=intent.owner,
            repository=intent.repository,
            repository_id=intent.repository_id,
            repository_node_id=intent.repository_node_id,
            publisher_app_id=intent.publisher_app_id,
        )
        pr = self.transport.request(
            "GET", f"/repos/{intent.owner}/{intent.repository}/pulls/{intent.pull_request_number}"
        )
        repo = pr.get("base", {}).get("repo", {})
        if (
            pr.get("number") != intent.pull_request_number
            or pr.get("node_id") != intent.pull_request_node_id
            or repo.get("id") != intent.repository_id
            or repo.get("node_id") != intent.repository_node_id
        ):
            raise EffectError("effect_target_mismatch")
        if fresh and (
            pr.get("head", {}).get("sha") != intent.head_sha or pr.get("state") != "open"
        ):
            raise EffectError("effect_target_moved")

    @staticmethod
    def _artifact(intent: CommentIntent, value: Mapping[str, Any]) -> tuple[str, str]:
        prefix = f"https://api.github.com/repos/{intent.owner}/{intent.repository}"
        user = value.get("user")
        identifier, node = value.get("id"), value.get("node_id")
        if (
            type(identifier) is not int
            or identifier <= 0
            or not isinstance(node, str)
            or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", node)
            or value.get("body") != intent.body
            or value.get("url") != f"{prefix}/issues/comments/{identifier}"
            or value.get("issue_url") != f"{prefix}/issues/{intent.pull_request_number}"
            or not isinstance(user, Mapping)
            or user.get("id") != intent.publisher_user_id
            or user.get("node_id") != intent.publisher_user_node_id
            or user.get("login") != intent.publisher_login
            or user.get("type") != "Bot"
        ):
            raise EffectError("effect_observation_mismatch")
        app = value.get("performed_via_github_app")
        if app is not None and (
            not isinstance(app, Mapping) or app.get("id") != intent.publisher_app_id
        ):
            raise EffectError("effect_observation_mismatch")
        return str(identifier), node

    def _readback(self, attempt: Attempt, *, guard: Callable[[bool], None] | None = None) -> tuple[str, str] | None:
        intent = attempt.intent
        self._target(intent, fresh=False, guard=guard)
        if attempt.artifact_id is not None:
            if guard is not None:
                guard(False)
            value = self.transport.request(
                "GET",
                f"/repos/{intent.owner}/{intent.repository}/issues/comments/{attempt.artifact_id}",
            )
            identity = self._artifact(intent, value)
            if identity != (attempt.artifact_id, attempt.artifact_node_id):
                raise EffectError("effect_observation_mismatch")
            return identity
        # Missing response after POST: bounded full scan. Absence, incomplete
        # pagination or duplicate markers must never authorize another POST.
        matches = []
        marker = "<!-- agentic-effect:" + intent.effect_id + " -->"
        for page in range(1, 21):
            if guard is not None:
                guard(False)
            values = self.transport.effect_comment_page(intent.pull_request_number, page)
            for value in values:
                if marker in str(value.get("body", "")):
                    matches.append(self._artifact(intent, value))
            if len(values) < 100:
                if len(matches) > 1:
                    raise EffectError("effect_observation_ambiguous")
                return matches[0] if matches else None
        raise EffectError("effect_reconciliation_incomplete")

    def publish_committed(
        self, intent: CommentIntent,
        authorize: Callable[[bool], PublicationAuthority],
    ) -> ObservedDeliveryArtifact:
        """Unattended publication; authority is re-resolved before each I/O.

        The journal, never the scheduling lease, grants the single POST.
        A caller losing its result can invoke this again only as a reader.
        """
        def guard(publish: bool) -> None:
            authority = authorize(publish)
            if not isinstance(authority, PublicationAuthority):
                raise EffectError("publication_authority_denied")
            authority.require(intent, publish=publish)

        guard(False)
        attempt = self.journal.find(intent)
        if attempt is None:
            guard(True)
            self._require_unexpired(intent)
            self._target(intent, fresh=True, guard=guard)
            # Preflight I/O may have outlived a stop request or the deadline.
            # Do not arm an effect we already know we cannot send.
            guard(True)
            self._require_unexpired(intent)
            attempt = self.journal.reserve(intent, "publication:" + intent.effect_id)
        if attempt.may_post:
            guard(True)
            self._require_unexpired(intent)
            # Recheck the remote head after waiting for the durable reservation.
            self._target(intent, fresh=True, guard=guard)
            guard(True)
            self._require_unexpired(intent)
            value = self.transport.request(
                "POST", f"/repos/{intent.owner}/{intent.repository}/issues/{intent.pull_request_number}/comments",
                body={"body": intent.body},
            )
            artifact, node = self._artifact(intent, value)
            self.journal.record(attempt, artifact, node, observed=False)
            attempt = self.journal.find(intent)
            if attempt is None:
                raise EffectError("effect_history_disappeared")
        identity = self._readback(attempt, guard=guard)
        if identity is None:
            raise EffectError("effect_outcome_uncertain")
        self.journal.record(attempt, *identity, observed=True)
        return ObservedDeliveryArtifact(identity[0], intent.sha256)

    def _require_unexpired(self, intent: CommentIntent) -> None:
        if self._clock() >= datetime.fromisoformat(intent.publish_before.replace("Z", "+00:00")):
            raise EffectError("effect_publication_expired")

    def submit(self, request: DeliverySubmissionRequest) -> SubmittedDeliveryArtifact:
        if request.delivery_kind != "github_comment":
            raise EffectError("unsupported_effect_kind")
        intent = self.resolver(request)
        if (
            not isinstance(intent, CommentIntent)
            or request.project_id != intent.project_id
            or dict(request.receiver)
            != {"type": "github", "repository_id": str(intent.repository_id)}
            or dict(request.payload) != intent.payload
        ):
            raise EffectError("effect_reference_mismatch")
        try:
            attempt = self.journal.lookup(request.project_id, request.delivery_id)
        except EffectError as exc:
            if exc.code != "unknown_external_effect":
                raise
            attempt = None
        if attempt is not None and attempt.intent != intent:
            raise EffectError("effect_intent_conflict")
        if attempt is None:
            # Historical effect with a new delivery ID is also discovered by
            # reserve's logical key; it never receives a second may_post permit.
            known = self.journal.find(intent)
            if known is None:
                if self._clock() >= datetime.fromisoformat(
                    intent.publish_before.replace("Z", "+00:00")
                ):
                    raise EffectError("effect_publication_expired")
                self._target(intent, fresh=True)
            attempt = self.journal.reserve(intent, request.delivery_id)
            if known is not None and attempt.may_post:
                raise EffectError("effect_history_disappeared")
        if attempt.may_post:
            # Target/authentication reads and the independent journal commit
            # can wait. A permit does not extend the original publication TTL.
            if self._clock() >= datetime.fromisoformat(
                intent.publish_before.replace("Z", "+00:00")
            ):
                raise EffectError("effect_publication_expired")
            value = self.transport.request(
                "POST",
                f"/repos/{intent.owner}/{intent.repository}/issues/{intent.pull_request_number}/comments",
                body={"body": intent.body},
            )
            artifact, node = self._artifact(intent, value)
            self.journal.record(attempt, artifact, node, observed=False)
        else:
            observed = self._readback(attempt)
            if observed is None:
                raise EffectError("effect_outcome_uncertain")
            artifact, node = observed
            self.journal.record(attempt, artifact, node, observed=True)
        return SubmittedDeliveryArtifact(artifact, intent.sha256)

    def observe(self, request: DeliveryObservationRequest) -> ObservedDeliveryArtifact | None:
        attempt = self.journal.lookup(request.project_id, request.delivery_id)
        intent = attempt.intent
        if (
            request.delivery_kind != "github_comment"
            or dict(request.receiver)
            != {"type": "github", "repository_id": str(intent.repository_id)}
            or request.expected_artifact_sha != intent.sha256
            or request.expected_artifact_id != attempt.artifact_id
        ):
            raise EffectError("effect_reference_mismatch")
        identity = self._readback(attempt)
        if identity is None:
            return None
        self.journal.record(attempt, *identity, observed=True)
        return ObservedDeliveryArtifact(identity[0], intent.sha256)
