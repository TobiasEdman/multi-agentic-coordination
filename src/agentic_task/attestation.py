"""Controller-signed, policy-pinned isolated worker attestations."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import re
from typing import Any, Mapping


_HASH = re.compile(r"[0-9a-f]{64}\Z")
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_EVIDENCE_FIELDS = frozenset(
    {
        "commit_sha",
        "image_digest",
        "command_sha256",
        "output_sha256",
        "exit_code",
        "timed_out",
    }
)
SIGNED_ATTESTATION_FIELDS = frozenset({*_EVIDENCE_FIELDS, "producer_id", "signature"})


@dataclass(frozen=True, slots=True)
class WorkerAttestationBinding:
    project_id: str
    submission_id: str
    assignment_id: str
    candidate_id: str
    agent_principal_id: str

    def __post_init__(self) -> None:
        for value in (
            self.project_id,
            self.submission_id,
            self.assignment_id,
            self.candidate_id,
            self.agent_principal_id,
        ):
            if (
                not value
                or value != value.strip()
                or len(value) > 256
                or any(ord(character) < 0x21 or ord(character) > 0x7E for character in value)
            ):
                raise ValueError("worker attestation binding is invalid")


class HMACWorkerAttestor:
    """Sign in the credential-owning controller; verify in the service."""

    def __init__(
        self,
        key: bytes,
        *,
        producer_id: str,
        image_digest: str,
        command_sha256: str,
    ) -> None:
        if len(key) < 32:
            raise ValueError("worker attestation key must contain at least 32 bytes")
        if (
            not producer_id
            or producer_id != producer_id.strip()
            or len(producer_id) > 128
            or not image_digest.startswith("sha256:")
            or not _HASH.fullmatch(image_digest.removeprefix("sha256:").lower())
            or not _HASH.fullmatch(command_sha256.lower())
        ):
            raise ValueError("worker attestation policy is invalid")
        self._key = bytes(key)
        self.producer_id = producer_id
        self.image_digest = "sha256:" + image_digest.removeprefix("sha256:").lower()
        self.command_sha256 = command_sha256.lower()

    def sign(
        self,
        evidence: Mapping[str, Any],
        binding: WorkerAttestationBinding,
    ) -> dict[str, Any]:
        normalized = self._normalize_evidence(evidence)
        body = {**normalized, "producer_id": self.producer_id}
        return {**body, "signature": self._signature(body, binding)}

    def verify(
        self,
        attestation: Mapping[str, Any],
        binding: WorkerAttestationBinding,
    ) -> bool:
        try:
            if set(attestation) != SIGNED_ATTESTATION_FIELDS:
                return False
            signature = attestation.get("signature")
            if not isinstance(signature, str) or not _HASH.fullmatch(signature.lower()):
                return False
            body = {key: value for key, value in attestation.items() if key != "signature"}
            normalized = self._normalize_evidence(body)
            if body.get("producer_id") != self.producer_id:
                return False
            expected_body = {**normalized, "producer_id": self.producer_id}
            return hmac.compare_digest(signature.lower(), self._signature(expected_body, binding))
        except (TypeError, ValueError):
            return False

    def _normalize_evidence(self, evidence: Mapping[str, Any]) -> dict[str, Any]:
        if set(evidence) - {"producer_id"} != _EVIDENCE_FIELDS:
            raise ValueError("worker evidence fields are invalid")
        commit_sha = evidence.get("commit_sha")
        image_digest = evidence.get("image_digest")
        command_sha256 = evidence.get("command_sha256")
        output_sha256 = evidence.get("output_sha256")
        exit_code = evidence.get("exit_code")
        timed_out = evidence.get("timed_out")
        if (
            not isinstance(commit_sha, str)
            or not _SHA.fullmatch(commit_sha.lower())
            or image_digest != self.image_digest
            or command_sha256 != self.command_sha256
            or not isinstance(output_sha256, str)
            or not _HASH.fullmatch(output_sha256.lower())
            or isinstance(exit_code, bool)
            or not isinstance(exit_code, int)
            or not isinstance(timed_out, bool)
        ):
            raise ValueError("worker evidence does not match protected policy")
        return {
            "commit_sha": commit_sha.lower(),
            "image_digest": self.image_digest,
            "command_sha256": self.command_sha256,
            "output_sha256": output_sha256.lower(),
            "exit_code": exit_code,
            "timed_out": timed_out,
        }

    def _signature(self, body: Mapping[str, Any], binding: WorkerAttestationBinding) -> str:
        payload = {
            "version": "worker-attestation-v1",
            "binding": {
                "project_id": binding.project_id,
                "submission_id": binding.submission_id,
                "assignment_id": binding.assignment_id,
                "candidate_id": binding.candidate_id,
                "agent_principal_id": binding.agent_principal_id,
            },
            "evidence": dict(body),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hmac.new(self._key, encoded, hashlib.sha256).hexdigest()


__all__ = [
    "HMACWorkerAttestor",
    "SIGNED_ATTESTATION_FIELDS",
    "WorkerAttestationBinding",
]
