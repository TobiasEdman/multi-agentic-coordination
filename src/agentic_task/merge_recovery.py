"""Immutable merge admission and independently committed effect attempts."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Any, Callable, Mapping
from uuid import uuid4

from agentic_task.claim_authority import ClaimAuthorityError, claim_authority_digest
from agentic_task.github_integration import (
    GitHubError,
    HistoricalMergeObservation,
    HistoricalMergeSubject,
)
from agentic_task.governance_policy import normalize_remote
from agentic_task.postgres import Cursor, PostgresStore, lock_project


class MergeRecoveryError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def canonical(value: Mapping[str, Any]) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def digest(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise MergeRecoveryError("invalid_merge_recovery_timestamp") from exc
    if not value.endswith("Z") or parsed.utcoffset() != timedelta(0):
        raise MergeRecoveryError("invalid_merge_recovery_timestamp")
    return parsed


def decoded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def require_policy_evidence(evidence: Mapping[str, Any], now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise MergeRecoveryError("merge_recovery_policy_unavailable")
    epoch = now.timestamp()
    if (
        any(
            evidence.get(field) is not True
            for field in ("active", "protected_branch_verified", "registration_matches")
        )
        or type(evidence.get("verified_at")) is not int
        or type(evidence.get("expires_at")) is not int
        or not 0 <= epoch - evidence["verified_at"] <= 300
        or not evidence["verified_at"] < evidence["expires_at"] <= evidence["verified_at"] + 300
        or epoch >= evidence["expires_at"]
    ):
        raise MergeRecoveryError("merge_recovery_policy_unavailable")


@dataclass(frozen=True)
class MergeRecoveryConfig:
    project_id: str
    service_identity: str
    owner: str
    repository: str
    repository_id: int
    repository_node_id: str
    target_branch: str
    integration_app_id: int
    authorized_after: str
    enabled: bool = False

    def __post_init__(self) -> None:
        timestamp(self.authorized_after)
        if (
            type(self.enabled) is not bool
            or type(self.repository_id) is not int
            or type(self.integration_app_id) is not int
            or not 0 < self.repository_id < 10**10
            or not 0 < self.integration_app_id < 10**10
            or not self.project_id
            or not self.service_identity
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", self.owner)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", self.repository)
            or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", self.repository_node_id)
            or not self.target_branch
        ):
            raise MergeRecoveryError("invalid_merge_recovery_config")

    def subject(self, source: Mapping[str, Any]) -> HistoricalMergeSubject:
        authorization = source.get("authorization")
        submission = source.get("submission")
        if not isinstance(authorization, Mapping) or not isinstance(submission, Mapping):
            raise MergeRecoveryError("invalid_merge_effect_source")
        if (
            submission.get("repository_id") != self.project_id
            or submission.get("target_branch") != self.target_branch
        ):
            raise MergeRecoveryError("merge_effect_source_project_mismatch")
        return HistoricalMergeSubject(
            repository=f"{self.owner}/{self.repository}",
            repository_id=self.repository_id,
            repository_node_id=self.repository_node_id,
            target_branch=self.target_branch,
            head_sha=str(authorization["head_sha"]),
            target_sha=str(authorization["target_sha"]),
            merge_commit_sha=str(authorization["prospective_merge_sha"]),
            merge_tree_sha=str(authorization["prospective_tree_sha"]),
            pull_request_number=int(authorization["pull_request_number"]),
            pull_request_node_id=str(authorization["pull_request_node_id"]),
        )


@dataclass(frozen=True)
class MergeAttempt:
    authorization_id: str
    subject: HistoricalMergeSubject
    fence: str
    status: str
    may_execute: bool = False


class MergeRecoveryRegistry:
    """Source transaction producer and independent pre-CAS attempt journal."""

    def __init__(
        self,
        store: PostgresStore,
        project_id: str,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.store, self.project = store, project_id
        self.clock = clock

    def config(self, cursor: Cursor) -> MergeRecoveryConfig | None:
        cursor.execute(
            "SELECT config FROM merge_recovery_projects WHERE project_id=%s", (self.project,)
        )
        row = cursor.fetchone()
        if row is None:
            return None
        config = MergeRecoveryConfig(**decoded(row[0]))
        if config.project_id != self.project:
            raise MergeRecoveryError("merge_recovery_config_project_mismatch")
        return config

    def materialize(self, cursor: Cursor, backend: Any) -> None:
        config = self.config(cursor)
        if config is None or backend is None:
            return
        for source in backend.merge_effect_sources(
            authorized_after=timestamp(config.authorized_after)
        ):
            authorization = source["authorization"]
            authorization_id = source["authorization_id"]
            source_sha = digest(source)
            subject = config.subject(source)
            cursor.execute(
                "SELECT source_sha256,subject_sha256 FROM merge_effect_subjects "
                "WHERE project_id=%s AND authorization_id=%s",
                (self.project, authorization_id),
            )
            row = cursor.fetchone()
            if row is not None:
                if row != (source_sha, subject.sha256):
                    raise MergeRecoveryError("merge_effect_source_conflict")
                continue
            if timestamp(str(authorization["issued_at"])) < timestamp(config.authorized_after):
                continue
            cursor.execute(
                "INSERT INTO merge_effect_subjects(project_id,authorization_id,submission_id,"
                "source,source_sha256,subject,subject_sha256) VALUES (%s,%s,%s,%s::json,%s,%s::json,%s)",
                (
                    self.project,
                    authorization_id,
                    source["submission_id"],
                    canonical(source),
                    source_sha,
                    canonical(asdict(subject)),
                    subject.sha256,
                ),
            )

    def _source(
        self,
        cursor: Cursor,
        authorization_id: str,
    ) -> tuple[dict[str, Any], HistoricalMergeSubject]:
        cursor.execute(
            "SELECT source,source_sha256,subject,subject_sha256 FROM merge_effect_subjects "
            "WHERE project_id=%s AND authorization_id=%s",
            (self.project, authorization_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise MergeRecoveryError("merge_effect_source_missing")
        source = decoded(row[0])
        subject = HistoricalMergeSubject(**decoded(row[2]))
        if (
            not isinstance(source, dict)
            or digest(source) != row[1]
            or subject.sha256 != row[3]
            or source.get("authorization_id") != authorization_id
        ):
            raise MergeRecoveryError("merge_effect_source_corrupt")
        return source, subject

    @staticmethod
    def _request_matches(source: Mapping[str, Any], request: Any) -> bool:
        authorization = source["authorization"]
        submission = source["submission"]
        fields = (
            "candidate_id",
            "head_sha",
            "target_sha",
            "prospective_merge_sha",
            "prospective_tree_sha",
            "pull_request_number",
            "pull_request_node_id",
            "goal_sha256",
            "policy_version",
            "policy_commit",
            "policy_hash",
            "required_ci_sha256",
            "reviewer_system_policy_version",
            "reviewer_system_policy_sha256",
            "task_id",
            "submission_kind",
            "claim_authority_sha256",
        )
        try:
            authority_sha256 = claim_authority_digest(request.claim_authority)
        except (AttributeError, ClaimAuthorityError, TypeError):
            return False
        return (
            source.get("authorization_id") == getattr(request, "authorization_id", None)
            and submission.get("repository_id") == getattr(request, "repository_id", None)
            and submission.get("target_branch") == getattr(request, "target_branch", None)
            and submission.get("task_id") == getattr(request, "task_id", None)
            and all(authorization.get(name) == getattr(request, name, None) for name in fields)
            and tuple(tuple(item) for item in authorization["required_check_apps"])
            == tuple(request.required_check_apps)
            and tuple(tuple(item) for item in authorization["successful_check_results"])
            == tuple(request.successful_check_results)
            and tuple(authorization["coordination_metadata_paths"])
            == tuple(request.coordination_metadata_paths)
            and authority_sha256 == request.claim_authority_sha256
            and authority_sha256 == authorization["claim_authority_sha256"]
        )

    def arm(self, request: Any) -> MergeAttempt:
        authorization_id = getattr(request, "authorization_id", None)
        if not isinstance(authorization_id, str) or not authorization_id:
            raise MergeRecoveryError("invalid_merge_effect_request")
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise MergeRecoveryError("merge_execution_authority_changed")
        fence = uuid4().hex
        with self.store.transaction() as cursor:
            config = self.config(cursor)
            if config is None or not config.enabled:
                raise MergeRecoveryError("merge_recovery_disabled")
            source, subject = self._source(cursor, authorization_id)
            if now >= timestamp(str(source.get("authorization", {}).get("expires_at", ""))):
                raise MergeRecoveryError("merge_execution_authority_changed")
            if not self._request_matches(source, request):
                raise MergeRecoveryError("merge_effect_request_conflict")
            cursor.execute(
                "INSERT INTO merge_effect_attempts(project_id,authorization_id,subject_sha256,fence) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING fence",
                (self.project, authorization_id, subject.sha256, fence),
            )
            created = cursor.fetchone()
            if created is None:
                cursor.execute(
                    "SELECT subject_sha256,fence,status FROM merge_effect_attempts "
                    "WHERE project_id=%s AND authorization_id=%s FOR UPDATE",
                    (self.project, authorization_id),
                )
                row = cursor.fetchone()
                if row is None or row[0] != subject.sha256:
                    raise MergeRecoveryError("merge_effect_attempt_conflict")
                return MergeAttempt(authorization_id, subject, row[1], row[2], False)
        return MergeAttempt(authorization_id, subject, fence, "armed", True)

    def existing(self, authorization_id: str) -> MergeAttempt:
        with self.store.transaction() as cursor:
            _, subject = self._source(cursor, authorization_id)
            cursor.execute(
                "SELECT subject_sha256,fence,status FROM merge_effect_attempts "
                "WHERE project_id=%s AND authorization_id=%s",
                (self.project, authorization_id),
            )
            row = cursor.fetchone()
        if row is None or row[0] != subject.sha256:
            raise MergeRecoveryError("merge_effect_attempt_missing")
        return MergeAttempt(authorization_id, subject, row[1], row[2], False)

    def authorize_current(
        self,
        cursor: Cursor,
        state: Any,
        authorization_id: str,
        evidence: Mapping[str, Any],
    ) -> tuple[
        MergeRecoveryConfig,
        dict[str, Any],
        MergeAttempt,
        HistoricalMergeObservation | None,
    ]:
        """Recheck current service authority under the project transaction."""

        require_policy_evidence(evidence, self.clock())
        config = self.config(cursor)
        if config is None or not config.enabled:
            raise MergeRecoveryError("merge_recovery_disabled")
        source, attempt, observation = self.read(cursor, authorization_id)
        if state is None:
            raise MergeRecoveryError("merge_effect_source_missing")
        actual = state.merge_effect_sources(authorization_id=authorization_id)
        cursor.execute(
            "SELECT organization_id,service_identity,canonical_remote,"
            "git_host_repository_id,target_branch,enabled,active_policy_commit,"
            "active_policy_hash,policy_version,emergency_stopped_at "
            "FROM repositories WHERE project_id=%s",
            (self.project,),
        )
        row = cursor.fetchone()
        expected_remote = normalize_remote(f"https://github.com/{config.owner}/{config.repository}")
        if row is not None:
            row = (*row[:2], normalize_remote(row[2]), *row[3:])
        expected = (
            evidence.get("organization_id"),
            config.service_identity,
            expected_remote,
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
            or actual != [source]
            or evidence.get("project_id") != config.project_id
            or evidence.get("service_identity") != config.service_identity
            or normalize_remote(str(evidence.get("canonical_remote", ""))) != expected_remote
            or evidence.get("git_host_repository_id") != str(config.repository_id)
            or evidence.get("target_branch") != config.target_branch
            or evidence.get("integration_app_id") != config.integration_app_id
        ):
            raise MergeRecoveryError("merge_recovery_authority_changed")
        require_policy_evidence(evidence, self.clock())
        return config, source, attempt, observation

    def require_execution_authority(self, attempt: MergeAttempt) -> None:
        """Recheck expiry and registered policy after the journal commit."""

        with self.store.transaction() as cursor:
            config = self.config(cursor)
            source, subject = self._source(cursor, attempt.authorization_id)
            authorization = source.get("authorization", {})
            cursor.execute(
                "SELECT subject_sha256,fence,status FROM merge_effect_attempts "
                "WHERE project_id=%s AND authorization_id=%s",
                (self.project, attempt.authorization_id),
            )
            attempt_row = cursor.fetchone()
            cursor.execute(
                "SELECT service_identity,canonical_remote,git_host_repository_id,"
                "target_branch,enabled,active_policy_commit,active_policy_hash,"
                "policy_version,emergency_stopped_at FROM repositories WHERE project_id=%s",
                (self.project,),
            )
            repository = cursor.fetchone()
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise MergeRecoveryError("merge_recovery_policy_unavailable")
        expected_remote = (
            normalize_remote(f"https://github.com/{config.owner}/{config.repository}")
            if config is not None
            else ""
        )
        if repository is not None:
            repository = (repository[0], normalize_remote(repository[1]), *repository[2:])
        if (
            config is None
            or not config.enabled
            or subject != attempt.subject
            or attempt_row != (attempt.subject.sha256, attempt.fence, "armed")
            or now >= timestamp(str(authorization.get("expires_at", "")))
            or repository
            != (
                config.service_identity,
                expected_remote,
                str(config.repository_id),
                config.target_branch,
                True,
                authorization.get("policy_commit"),
                authorization.get("policy_hash"),
                authorization.get("policy_version"),
                None,
            )
        ):
            raise MergeRecoveryError("merge_execution_authority_changed")

    def mark_returned(self, attempt: MergeAttempt) -> None:
        with self.store.transaction() as cursor:
            cursor.execute(
                "UPDATE merge_effect_attempts SET status=CASE WHEN status='armed' THEN 'returned' ELSE status END,"
                "returned_at=COALESCE(returned_at,clock_timestamp()),last_error=NULL,"
                "next_attempt_at=clock_timestamp() WHERE project_id=%s AND authorization_id=%s "
                "AND subject_sha256=%s AND fence=%s",
                (self.project, attempt.authorization_id, attempt.subject.sha256, attempt.fence),
            )
            if getattr(cursor, "rowcount", 1) != 1:
                raise MergeRecoveryError("merge_effect_attempt_conflict")

    def due(self) -> str | None:
        with self.store.transaction() as cursor:
            cursor.execute(
                "WITH due AS (SELECT project_id,authorization_id FROM merge_effect_attempts "
                "WHERE project_id=%s AND status IN ('armed','returned','observed') "
                "AND next_attempt_at<=clock_timestamp() ORDER BY next_attempt_at,authorization_id "
                "LIMIT 1 FOR UPDATE SKIP LOCKED) UPDATE merge_effect_attempts a "
                "SET next_attempt_at=clock_timestamp()+interval '60 seconds',attempts=attempts+1 "
                "FROM due WHERE a.project_id=due.project_id "
                "AND a.authorization_id=due.authorization_id RETURNING a.authorization_id",
                (self.project,),
            )
            row = cursor.fetchone()
        return row[0] if row else None

    def read(
        self,
        cursor: Cursor,
        authorization_id: str,
    ) -> tuple[dict[str, Any], MergeAttempt, HistoricalMergeObservation | None]:
        source, subject = self._source(cursor, authorization_id)
        cursor.execute(
            "SELECT subject_sha256,fence,status,observation,observation_sha256 "
            "FROM merge_effect_attempts WHERE project_id=%s AND authorization_id=%s",
            (self.project, authorization_id),
        )
        row = cursor.fetchone()
        if row is None or row[0] != subject.sha256:
            raise MergeRecoveryError("merge_effect_attempt_missing")
        observation = None
        if row[3] is not None:
            raw = decoded(row[3])
            if not isinstance(raw, dict) or digest(raw) != row[4]:
                raise MergeRecoveryError("merge_effect_observation_corrupt")
            raw_subject = raw.get("subject")
            if not isinstance(raw_subject, dict):
                raise MergeRecoveryError("merge_effect_observation_corrupt")
            observation = HistoricalMergeObservation(
                subject=HistoricalMergeSubject(**raw_subject),
                merged_at=str(raw.get("merged_at", "")),
                observed_at=str(raw.get("observed_at", "")),
            )
            if observation.subject != subject:
                raise MergeRecoveryError("merge_effect_observation_conflict")
        return (
            source,
            MergeAttempt(authorization_id, subject, row[1], row[2], False),
            observation,
        )

    def record_observation(
        self,
        attempt: MergeAttempt,
        observation: HistoricalMergeObservation,
    ) -> None:
        if observation.subject != attempt.subject:
            raise MergeRecoveryError("merge_effect_observation_conflict")
        value = asdict(observation)
        value_sha = digest(value)
        with self.store.transaction() as cursor:
            cursor.execute(
                "SELECT subject_sha256,fence,status,observation_sha256 "
                "FROM merge_effect_attempts WHERE project_id=%s AND authorization_id=%s FOR UPDATE",
                (self.project, attempt.authorization_id),
            )
            row = cursor.fetchone()
            if (
                row is None
                or row[0] != attempt.subject.sha256
                or row[1] != attempt.fence
                or row[2] not in {"armed", "returned", "observed"}
                or (row[3] is not None and row[3] != value_sha)
            ):
                raise MergeRecoveryError("merge_effect_observation_conflict")
            cursor.execute(
                "UPDATE merge_effect_attempts SET status='observed',"
                "observation=COALESCE(observation,%s::json),"
                "observation_sha256=COALESCE(observation_sha256,%s),"
                "observed_at=COALESCE(observed_at,%s::timestamptz),last_error=NULL,"
                "next_attempt_at=clock_timestamp() WHERE project_id=%s AND authorization_id=%s",
                (
                    canonical(value),
                    value_sha,
                    observation.observed_at,
                    self.project,
                    attempt.authorization_id,
                ),
            )

    def finish(self, attempt: MergeAttempt, *, disposition: str, reason: str | None) -> None:
        if disposition not in {"settled", "historical"}:
            raise MergeRecoveryError("invalid_merge_effect_disposition")
        with self.store.transaction() as cursor:
            cursor.execute(
                "UPDATE merge_effect_attempts SET status=%s,last_error=%s,"
                "settled_at=COALESCE(settled_at,clock_timestamp()),"
                "next_attempt_at=clock_timestamp() WHERE project_id=%s "
                "AND authorization_id=%s AND subject_sha256=%s AND fence=%s "
                "AND status IN ('observed','settled','historical')",
                (
                    disposition,
                    reason,
                    self.project,
                    attempt.authorization_id,
                    attempt.subject.sha256,
                    attempt.fence,
                ),
            )
            if getattr(cursor, "rowcount", 1) != 1:
                raise MergeRecoveryError("merge_effect_attempt_conflict")

    def fail(self, attempt: MergeAttempt, code: str) -> None:
        safe = code if re.fullmatch(r"[a-z][a-z0-9_]{2,100}", code) else "merge_io_unavailable"
        with self.store.transaction() as cursor:
            cursor.execute(
                "UPDATE merge_effect_attempts SET last_error=%s,"
                "next_attempt_at=clock_timestamp()+interval '1 second'"
                "*LEAST(3600,5*power(2,LEAST(attempts,10))) "
                "WHERE project_id=%s AND authorization_id=%s "
                "AND subject_sha256=%s AND fence=%s "
                "AND status IN ('armed','returned','observed')",
                (
                    safe,
                    self.project,
                    attempt.authorization_id,
                    attempt.subject.sha256,
                    attempt.fence,
                ),
            )

    def status(self, cursor: Cursor, submission_id: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT a.authorization_id,a.status,a.attempts,a.last_error,a.created_at,"
            "a.returned_at,a.observed_at,a.settled_at,a.next_attempt_at "
            "FROM merge_effect_attempts a JOIN merge_effect_subjects s "
            "ON s.project_id=a.project_id AND s.authorization_id=a.authorization_id "
            "WHERE a.project_id=%s AND s.submission_id=%s ORDER BY a.authorization_id",
            (self.project, submission_id),
        )
        actions = {
            "armed": "observe_exact_merge",
            "returned": "observe_exact_merge",
            "observed": "settle_governance_history",
            "settled": "monitor_recorded_merge",
            "historical": "review_current_workflow_conflict",
        }

        def utc(value: Any) -> str | None:
            return value.isoformat().replace("+00:00", "Z") if value is not None else None

        return [
            {
                "authorization_id": row[0],
                "status": row[1],
                "attempts": row[2],
                "last_error": row[3],
                "created_at": utc(row[4]),
                "returned_at": utc(row[5]),
                "observed_at": utc(row[6]),
                "settled_at": utc(row[7]),
                "next_attempt_at": utc(row[8]) if row[1] not in {"settled", "historical"} else None,
                "uncertain": row[1] in {"armed", "returned"},
                "next_action": actions[row[1]],
            }
            for row in cursor.fetchall()
        ]


class MergeRecoveryDispatcher:
    """Observe an armed effect and settle only its committed historical subject."""

    def __init__(
        self,
        registry: MergeRecoveryRegistry,
        backend: Any,
        gateway: Any,
        resolve_policy: Callable[[], Mapping[str, Any]],
        *,
        stopped: Callable[[], bool] = lambda: False,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.registry = registry
        self.backend = backend
        self.gateway = gateway
        self.resolve_policy = resolve_policy
        self.stopped = stopped
        self.clock = clock

    def authorize(
        self,
        authorization_id: str,
    ) -> tuple[
        MergeRecoveryConfig,
        dict[str, Any],
        MergeAttempt,
        HistoricalMergeObservation | None,
        Mapping[str, Any],
    ]:
        if self.stopped():
            raise MergeRecoveryError("merge_recovery_stopped")
        evidence = self.resolve_policy()
        now = self.clock()
        require_policy_evidence(evidence, now)

        def resolved(
            cursor: Cursor, state: Any
        ) -> tuple[
            MergeRecoveryConfig,
            dict[str, Any],
            MergeAttempt,
            HistoricalMergeObservation | None,
        ]:
            return self.registry.authorize_current(
                cursor,
                state,
                authorization_id,
                evidence,
            )

        result = self.backend.read_publication_context(resolved)
        if self.stopped():
            raise MergeRecoveryError("merge_recovery_stopped")
        require_policy_evidence(evidence, self.clock())
        return (*result, evidence)

    def once(self) -> bool:
        if self.stopped():
            return False
        authorization_id = self.registry.due()
        if authorization_id is None:
            return False
        attempt: MergeAttempt | None = None
        try:
            attempt = self.registry.existing(authorization_id)
            config, source, attempt, observation, _ = self.authorize(authorization_id)
            if observation is None:
                observation = self.gateway.observe_merge(
                    project_id=config.project_id,
                    subject=attempt.subject,
                    guard=lambda: self.authorize(authorization_id),
                )
                self.registry.record_observation(attempt, observation)
            config, source, attempt, current, evidence = self.authorize(authorization_id)
            if current != observation:
                raise MergeRecoveryError("merge_effect_observation_conflict")
            result = self.backend.settle_merge_recovery(
                source,
                observation,
                service_identity=config.service_identity,
                settled_at=self.clock(),
                policy_evidence=evidence,
            )
            self.registry.finish(
                attempt,
                disposition=str(result["disposition"]),
                reason=result.get("reason"),
            )
        except Exception as exc:
            if attempt is not None:
                if isinstance(exc, (MergeRecoveryError, GitHubError)):
                    code = exc.code
                else:
                    code = "merge_io_unavailable"
                self.registry.fail(attempt, code)
        return True


def provision_merge_recovery(store: PostgresStore, config: MergeRecoveryConfig) -> None:
    """Migration-owner activation; existing authorization history is refused."""

    with store.transaction() as cursor:
        lock_project(cursor, config.project_id)
        cursor.execute(
            "SELECT config FROM merge_recovery_projects WHERE project_id=%s FOR UPDATE",
            (config.project_id,),
        )
        existing_row = cursor.fetchone()
        if existing_row is not None:
            existing = MergeRecoveryConfig(**decoded(existing_row[0]))
            immutable_existing = {**asdict(existing), "enabled": config.enabled}
            if immutable_existing != asdict(config):
                raise MergeRecoveryError("merge_recovery_config_immutable")
            cursor.execute(
                "UPDATE merge_recovery_projects SET config=%s::json WHERE project_id=%s",
                (canonical(asdict(config)), config.project_id),
            )
            return
        cursor.execute(
            "SELECT state FROM coordination_snapshots WHERE project_id=%s "
            "ORDER BY sequence DESC LIMIT 1",
            (config.project_id,),
        )
        snapshot_row = cursor.fetchone()
        snapshot = decoded(snapshot_row[0]) if snapshot_row is not None else {}
        backend = snapshot.get("backend", {}) if isinstance(snapshot, dict) else {}
        authorizations = (
            backend.get("merge_authorizations", {}) if isinstance(backend, dict) else {}
        )
        if not isinstance(authorizations, dict) or authorizations:
            raise MergeRecoveryError("merge_recovery_requires_clean_cutover")
        cursor.execute(
            "INSERT INTO merge_recovery_projects(project_id,config) VALUES (%s,%s::json)",
            (config.project_id, canonical(asdict(config))),
        )
