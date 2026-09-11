"""Transactional accepted-review jobs and a restartable, service-owned dispatcher."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Callable, Mapping

from agentic_task.github_effects import (
    CommentIntent,
    EffectError,
    GitHubCommentPublisher,
    PublicationAuthority,
    PostgresEffectJournal,
    canonical,
    digest,
)
from agentic_task.postgres import Cursor, PostgresStore, lock_project
from agentic_task.governance_policy import normalize_remote


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not value.endswith("Z") or parsed.utcoffset() != timedelta(0):
        raise ValueError("publication timestamp must be UTC")
    return parsed


def decoded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


@dataclass(frozen=True)
class PublicationConfig:
    project_id: str
    service_identity: str
    owner: str
    repository: str
    repository_id: int
    repository_node_id: str
    target_branch: str
    publisher_app_id: int
    publisher_user_id: int
    publisher_user_node_id: str
    publisher_login: str
    accepted_after: str
    ttl_seconds: int
    enabled: bool = False

    def __post_init__(self) -> None:
        timestamp(self.accepted_after)
        if (
            type(self.enabled) is not bool
            or type(self.ttl_seconds) is not int
            or not 60 <= self.ttl_seconds <= 604800
            or not self.service_identity
            or not self.target_branch
        ):
            raise ValueError("invalid publication configuration")
        # Reuse the concrete target/publisher validator; no external authority.
        self.intent(
            {
                "review": {
                    "repository_id": self.project_id,
                    "attestation_id": "validation",
                    "head_sha": "a" * 40,
                    "goal_sha256": "b" * 64,
                    "integrity_hash": "c" * 64,
                    "timestamp": self.accepted_after,
                },
                "pull_request_number": 1,
                "pull_request_node_id": "PR_validation",
            },
            content="Configuration validation",
        )

    def intent(self, source: Mapping[str, Any], *, content: str | None = None) -> CommentIntent:
        review = source["review"]
        if review["repository_id"] != self.project_id:
            raise EffectError("publication_source_project_mismatch")
        before = timestamp(review["timestamp"]) + timedelta(seconds=self.ttl_seconds)
        return CommentIntent(
            project_id=self.project_id,
            owner=self.owner,
            repository=self.repository,
            repository_id=self.repository_id,
            repository_node_id=self.repository_node_id,
            pull_request_number=int(source["pull_request_number"]),
            pull_request_node_id=source["pull_request_node_id"],
            head_sha=review["head_sha"],
            goal_digest=review["goal_sha256"].removeprefix("sha256:"),
            attestation_id=review["attestation_id"],
            attestation_sha256=review["integrity_hash"],
            publisher_app_id=self.publisher_app_id,
            publisher_user_id=self.publisher_user_id,
            publisher_user_node_id=self.publisher_user_node_id,
            publisher_login=self.publisher_login,
            content=content if content is not None else render_notice(source),
            publish_before=before.isoformat().replace("+00:00", "Z"),
        )


def render_notice(source: Mapping[str, Any]) -> str:
    """Fixed labels, escaped provenance. Never forward findings as instructions."""
    review = source["review"]
    actor = review["reviewer"]
    human = source.get("human_principal_id")
    if not isinstance(human, str) or not human:
        raise EffectError("publication_human_provenance_missing")

    def safe(value: Any) -> str:
        # HTML entities prevent mentions, Markdown links and code-fence escape.
        return "".join(
            c if c.isascii() and (c.isalnum() or c in " ._:-/") else f"&#{ord(c)};"
            for c in str(value)
        )

    fields = (
        ("Accepted review", review["attestation_id"]),
        ("Submission", review["submission_id"]),
        ("Result", review["verdict"]),
        ("Reviewed SHA", review["head_sha"]),
        ("Goal", review["goal_sha256"]),
        ("Accepted at", review["timestamp"]),
        ("Reviewer principal", actor["principal_id"]),
        ("Human principal", human),
        ("Delegation root", actor["delegation_root_id"]),
        ("Delegation lineage", " / ".join(actor["delegation_lineage"]) or "root"),
        ("Runtime", actor["runtime"]),
        ("Model", actor["model"]),
        ("Vendor", actor["vendor"]),
        ("Role", review["role"]),
        ("Attestation digest", review["integrity_hash"]),
    )
    return (
        "Historical review record accepted by the coordination service.\n"
        "This comment grants no GitHub approval or merge authorization.\n\n"
        + "\n".join(f"{label}: {safe(value)}" for label, value in fields)
    )


class PublicationJobs:
    def __init__(self, store: PostgresStore, project_id: str) -> None:
        self.store, self.project = store, project_id

    def config(self, cursor: Cursor) -> PublicationConfig | None:
        cursor.execute(
            "SELECT config FROM publication_projects WHERE project_id=%s", (self.project,)
        )
        row = cursor.fetchone()
        if row is None:
            return None
        value = PublicationConfig(**decoded(row[0]))
        if value.project_id != self.project:
            raise EffectError("publication_config_project_mismatch")
        return value

    def materialize(self, cursor: Cursor, backend: Any) -> None:
        config = self.config(cursor)
        if config is None or backend is None:
            return
        for source in backend.publication_sources(accepted_after=timestamp(config.accepted_after)):
            review = source["review"]
            if timestamp(review["timestamp"]) < timestamp(config.accepted_after):
                continue
            if source.get("unsupported_reason") == "legacy_review_without_goal":
                cursor.execute(
                    "INSERT INTO publication_exclusions(project_id,attestation_id,submission_id,source_sha256,reason) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (
                        self.project,
                        review["attestation_id"],
                        review["submission_id"],
                        digest(source),
                        source["unsupported_reason"],
                    ),
                )
                cursor.execute(
                    "SELECT source_sha256 FROM publication_exclusions WHERE project_id=%s AND attestation_id=%s",
                    (self.project, review["attestation_id"]),
                )
                if cursor.fetchone()[0] != digest(source):
                    raise EffectError("publication_source_conflict")
                continue
            # Logical key is stable independently of configuration/renderer.
            effect = "github-comment-" + digest(
                {
                    "project_id": self.project,
                    "attestation_id": review["attestation_id"],
                    "kind": "github_comment",
                }
            )
            source_hash = digest(source)
            cursor.execute(
                "SELECT source_sha256 FROM publication_jobs WHERE project_id=%s AND effect_id=%s",
                (self.project, effect),
            )
            row = cursor.fetchone()
            if row is not None:
                if row[0] != source_hash:
                    raise EffectError("publication_source_conflict")
                continue
            intent = config.intent(source)
            cursor.execute(
                "INSERT INTO publication_jobs(project_id,effect_id,submission_id,source,source_sha256,intent,intent_sha256) "
                "VALUES (%s,%s,%s,%s::json,%s,%s::json,%s)",
                (
                    self.project,
                    effect,
                    review["submission_id"],
                    canonical(source),
                    source_hash,
                    canonical(asdict(intent)),
                    intent.sha256,
                ),
            )

    def status(self, cursor: Cursor, submission_id: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT effect_id,status,attempts,last_error,artifact_id,next_attempt_at "
            "FROM publication_jobs WHERE project_id=%s AND submission_id=%s ORDER BY effect_id",
            (self.project, submission_id),
        )
        results = [
            dict(
                zip(
                    (
                        "effect_id",
                        "status",
                        "attempts",
                        "last_error",
                        "artifact_id",
                        "next_attempt_at",
                    ),
                    (*row[:5], row[5].isoformat().replace("+00:00", "Z")),
                    strict=True,
                )
            )
            for row in cursor.fetchall()
        ]
        cursor.execute(
            "SELECT attestation_id,reason FROM publication_exclusions WHERE project_id=%s AND submission_id=%s "
            "ORDER BY attestation_id",
            (self.project, submission_id),
        )
        results.extend(
            {
                "effect_id": None,
                "attestation_id": row[0],
                "status": "excluded",
                "last_error": row[1],
                "attempts": 0,
                "artifact_id": None,
                "next_attempt_at": None,
            }
            for row in cursor.fetchall()
        )
        return results

    def reserve_allowed(self, cursor: Cursor, intent: CommentIntent) -> None:
        # Same row lock as permanent blocking, in the journal transaction.
        cursor.execute(
            "SELECT status,intent_sha256 FROM publication_jobs WHERE project_id=%s AND effect_id=%s FOR UPDATE",
            (self.project, intent.effect_id),
        )
        row = cursor.fetchone()
        if row is None or row[0] not in {"pending", "uncertain"} or row[1] != intent.sha256:
            raise EffectError("publication_job_not_publishable")

    def due(self) -> str | None:
        # A short reservation schedules work, never grants a POST. Process
        # death merely delays the next GET/reconciliation, at most 60 seconds.
        with self.store.transaction() as cursor:
            cursor.execute(
                "WITH due AS (SELECT project_id,effect_id FROM publication_jobs "
                "WHERE project_id=%s AND status IN ('pending','uncertain') "
                "AND next_attempt_at <= clock_timestamp() ORDER BY next_attempt_at,effect_id "
                "LIMIT 1 FOR UPDATE SKIP LOCKED) UPDATE publication_jobs j "
                "SET next_attempt_at=clock_timestamp()+interval '60 seconds',attempts=attempts+1 "
                "FROM due WHERE j.project_id=due.project_id AND j.effect_id=due.effect_id RETURNING j.effect_id",
                (self.project,),
            )
            row = cursor.fetchone()
        return row[0] if row else None

    def read(self, cursor: Cursor, effect_id: str) -> tuple[dict[str, Any], CommentIntent]:
        cursor.execute(
            "SELECT source,source_sha256,intent,intent_sha256 FROM publication_jobs "
            "WHERE project_id=%s AND effect_id=%s",
            (self.project, effect_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise EffectError("publication_job_missing")
        source, intent = decoded(row[0]), CommentIntent(**decoded(row[2]))
        if (
            digest(source) != row[1]
            or intent.sha256 != row[3]
            or intent.project_id != self.project
            or intent.effect_id != effect_id
        ):
            raise EffectError("publication_job_corrupt")
        return source, intent

    def finish(
        self,
        effect: str,
        *,
        artifact: str | None = None,
        error: str | None = None,
        permanent: bool = False,
    ) -> None:
        with self.store.transaction() as cursor:
            # A concurrent in-flight attempt always keeps GET recovery alive.
            # Acquire the row before testing journal existence, so a waited-for
            # reservation commit is visible to the next SQL statement too.
            cursor.execute(
                "SELECT status FROM publication_jobs WHERE project_id=%s AND effect_id=%s FOR UPDATE",
                (self.project, effect),
            )
            row = cursor.fetchone()
            if row is None or row[0] not in {"pending", "uncertain"}:
                return
            cursor.execute(
                "UPDATE publication_jobs j SET status=CASE WHEN %s::text IS NOT NULL THEN 'observed' "
                "WHEN %s AND NOT EXISTS (SELECT 1 FROM external_effect_attempts a "
                "WHERE a.project_id=j.project_id AND a.effect_id=j.effect_id) THEN 'blocked' "
                "ELSE 'uncertain' END,artifact_id=%s,last_error=%s,updated_at=clock_timestamp(),"
                "next_attempt_at=clock_timestamp()+interval '1 second'*LEAST(3600,5*power(2,LEAST(attempts,10))) "
                "WHERE project_id=%s AND effect_id=%s AND status IN ('pending','uncertain')",
                (artifact, permanent, artifact, error, self.project, effect),
            )


class PublicationDispatcher:
    def __init__(
        self,
        jobs: PublicationJobs,
        backend: Any,
        publisher: GitHubCommentPublisher,
        resolve_policy: Callable[[], Mapping[str, Any]],
        *,
        stopped: Callable[[], bool] = lambda: False,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.jobs, self.backend, self.publisher = jobs, backend, publisher
        self.resolve_policy, self.stopped, self.clock = resolve_policy, stopped, clock
        if not isinstance(publisher.journal, PostgresEffectJournal):
            raise ValueError("publication dispatcher requires durable PostgreSQL journal")
        publisher.journal.reserve_guard = self.reserve_allowed

    def reserve_allowed(self, cursor: Cursor, intent: CommentIntent) -> None:
        if self.stopped():
            raise EffectError("publication_stopped")
        self.jobs.reserve_allowed(cursor, intent)
        # Row-lock waits cannot extend a deadline or ignore graceful shutdown.
        if self.stopped():
            raise EffectError("publication_stopped")
        if self.clock() >= timestamp(intent.publish_before):
            raise EffectError("effect_publication_expired")

    def authorize(self, effect: str, publish: bool) -> PublicationAuthority:
        if self.stopped():
            raise EffectError("publication_stopped")
        # The signed current policy resolver does its own short DB read, outside
        # the project lock. Recheck its registration tuple under that lock.
        evidence = self.resolve_policy()
        now = self.clock().timestamp()
        if (
            any(
                evidence.get(k) is not True
                for k in ("active", "protected_branch_verified", "registration_matches")
            )
            or type(evidence.get("verified_at")) is not int
            or type(evidence.get("expires_at")) is not int
            or not 0 <= now - evidence["verified_at"] <= 300
            or not evidence["verified_at"] < evidence["expires_at"] <= evidence["verified_at"] + 300
            or now >= evidence["expires_at"]
        ):
            raise EffectError("publication_policy_unavailable")

        def resolved(cursor: Cursor, state: Any) -> PublicationAuthority:
            config = self.jobs.config(cursor)
            if config is None or not config.enabled:
                raise EffectError("publication_disabled")
            source, intent = self.jobs.read(cursor, effect)
            if state is None:
                raise EffectError("publication_source_missing")
            cursor.execute(
                "SELECT organization_id,service_identity,canonical_remote,git_host_repository_id,target_branch,"
                "enabled,active_policy_commit,active_policy_hash,policy_version,emergency_stopped_at "
                "FROM repositories WHERE project_id=%s",
                (self.jobs.project,),
            )
            row = cursor.fetchone()
            if row is not None:
                row = (*row[:2], normalize_remote(row[2]), *row[3:])
            expected = (
                evidence.get("organization_id"),
                config.service_identity,
                normalize_remote(f"https://github.com/{config.owner}/{config.repository}"),
                str(config.repository_id),
                config.target_branch,
                True,
                evidence.get("policy_commit"),
                evidence.get("policy_hash"),
                evidence.get("policy_version"),
                None,
            )
            if (
                row != expected
                or evidence.get("project_id") != self.jobs.project
                or evidence.get("service_identity") != config.service_identity
                or normalize_remote(str(evidence.get("canonical_remote", ""))) != expected[2]
                or evidence.get("git_host_repository_id") != expected[3]
                or evidence.get("target_branch") != config.target_branch
            ):
                raise EffectError("publication_registration_changed")
            if any(
                getattr(config, key) != getattr(intent, key)
                for key in (
                    "owner",
                    "repository",
                    "repository_id",
                    "repository_node_id",
                    "publisher_app_id",
                    "publisher_user_id",
                    "publisher_user_node_id",
                    "publisher_login",
                )
            ):
                raise EffectError("publication_publisher_changed")
            # Verify saved source against committed history, not an RPC body.
            actual = next(
                (
                    s
                    for s in state.publication_sources(attestation_id=intent.attestation_id)
                    if s["review"]["attestation_id"] == intent.attestation_id
                ),
                None,
            )
            if actual != source:
                raise EffectError("publication_source_conflict")
            review = source["review"]
            if publish:
                cursor.execute(
                    "SELECT status FROM publication_jobs WHERE project_id=%s AND effect_id=%s",
                    (self.jobs.project, effect),
                )
                if cursor.fetchone()[0] not in {"pending", "uncertain"}:
                    raise EffectError("publication_job_not_publishable")
                if any(
                    review[k] != evidence[k]
                    for k in ("policy_commit", "policy_hash", "policy_version")
                ):
                    raise EffectError("publication_policy_superseded")
                if not state.publication_is_current(source):
                    raise EffectError("publication_source_superseded")
            return PublicationAuthority(
                self.jobs.project, config.service_identity, intent.sha256, publish
            )

        result = self.backend.read_publication_context(resolved)
        if self.stopped():
            raise EffectError("publication_stopped")
        after = self.clock().timestamp()
        if not 0 <= after - evidence["verified_at"] <= 300 or after >= evidence["expires_at"]:
            raise EffectError("publication_policy_unavailable")
        return result

    def once(self) -> bool:
        if self.stopped():
            return False
        # Recovery for accepted records written before publication activation.
        self.backend.backfill_publications()
        effect = self.jobs.due()
        if effect is None:
            return False
        try:
            with self.jobs.store.transaction() as cursor:
                _, intent = self.jobs.read(cursor, effect)
            observed = self.publisher.publish_committed(
                intent, lambda publish: self.authorize(effect, publish)
            )
        except Exception as exc:
            safe_codes = {
                "publication_policy_superseded",
                "publication_source_superseded",
                "effect_publication_expired",
                "effect_target_moved",
            }
            code = exc.code if isinstance(exc, EffectError) else "publication_io_unavailable"
            self.jobs.finish(effect, error=code, permanent=code in safe_codes)
        else:
            self.jobs.finish(effect, artifact=observed.artifact_id)
        return True


def provision_publication(store: PostgresStore, config: PublicationConfig) -> None:
    """Migration-owner operation; enabling is explicit protected deployment input."""
    with store.transaction() as cursor:
        lock_project(cursor, config.project_id)
        cursor.execute(
            "INSERT INTO publication_projects(project_id,config) VALUES (%s,%s::json) "
            "ON CONFLICT (project_id) DO UPDATE SET config=EXCLUDED.config",
            (config.project_id, canonical(asdict(config))),
        )
