from __future__ import annotations

from agentic_task.attestation import HMACWorkerAttestor, WorkerAttestationBinding


def _binding() -> WorkerAttestationBinding:
    return WorkerAttestationBinding(
        project_id="example-consumer-pilot",
        submission_id="submission-1",
        assignment_id="assignment-1",
        candidate_id="assignment-1",
        agent_principal_id="agent-integration",
    )


def _evidence() -> dict[str, object]:
    return {
        "commit_sha": "a" * 40,
        "image_digest": "sha256:" + "b" * 64,
        "command_sha256": "c" * 64,
        "output_sha256": "d" * 64,
        "exit_code": 0,
        "timed_out": False,
    }


def test_attestation_is_exactly_policy_and_candidate_bound() -> None:
    attestor = HMACWorkerAttestor(
        b"k" * 32,
        producer_id="pilot-runner-v1",
        image_digest="sha256:" + "b" * 64,
        command_sha256="c" * 64,
    )
    signed = attestor.sign(_evidence(), _binding())

    assert attestor.verify(signed, _binding())
    assert not attestor.verify(
        signed,
        WorkerAttestationBinding(
            project_id="example-consumer-pilot",
            submission_id="submission-1",
            assignment_id="assignment-2",
            candidate_id="assignment-2",
            agent_principal_id="agent-integration",
        ),
    )
    assert not attestor.verify({**signed, "output_sha256": "e" * 64}, _binding())


def test_attestor_rejects_unpinned_image_or_command() -> None:
    attestor = HMACWorkerAttestor(
        b"k" * 32,
        producer_id="pilot-runner-v1",
        image_digest="sha256:" + "b" * 64,
        command_sha256="c" * 64,
    )

    for field, value in (
        ("image_digest", "sha256:" + "9" * 64),
        ("command_sha256", "9" * 64),
    ):
        altered = {**_evidence(), field: value}
        try:
            attestor.sign(altered, _binding())
        except ValueError:
            pass
        else:  # pragma: no cover - assertion spelling keeps dependencies minimal
            raise AssertionError(f"unpinned {field} was signed")
