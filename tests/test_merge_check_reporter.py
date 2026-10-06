"""Exercise the real default-branch reporter with credential-free API fixtures."""
from copy import deepcopy
import importlib.util
from pathlib import Path
import json
import os
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/report-merge-checks.py"
spec = importlib.util.spec_from_file_location("merge_reporter", SCRIPT)
reporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reporter)
BASE, HEAD, MERGE, TRUST, BLOB = (c * 40 for c in "abcde")


class FakeAPI:
    def __init__(self, workflow="CI"):
        self.calls, self.writes, self.checks = [], [], []
        self.repo = {"id": 42, "full_name": "o/r", "default_branch": "main"}
        self.event = {"action": "completed", "repository": self.repo,
                      "workflow_run": {"id": 7, "run_attempt": 2}}
        path, names = reporter.POLICIES[workflow]
        self.path = path
        self.run = dict(id=7, run_attempt=2, repository=self.repo, head_repository=self.repo,
                        event="pull_request", status="completed", name=workflow,
                        path=path, workflow_id=9, pull_requests=[{"number": 3}], head_sha=HEAD)
        self.pull = dict(number=3, state="open", merge_commit_sha=MERGE,
                         base={"ref": "main", "repo": self.repo, "sha": BASE},
                         head={"repo": self.repo, "sha": HEAD})
        self.jobs = [dict(name=n, run_id=7, head_sha=HEAD, status="completed", conclusion="success")
                     for n in (*names, "merge-result 3 " + MERGE)]
        self.commit = {"sha": MERGE, "parents": [{"sha": BASE}, {"sha": HEAD}]}
        self.blobs = {ref: dict(type="file", path=path, sha=BLOB) for ref in (HEAD, MERGE, TRUST)}
        self.overrides = {}
        self.run_reads = 0

    def __call__(self, path, body=None):
        self.calls.append((path, body))
        if path in self.overrides:
            value = self.overrides[path]
            if isinstance(value, Exception):
                raise value
            return deepcopy(value)
        if path == "/actions/runs/7":
            self.run_reads += 1
            return deepcopy(self.run)
        if path.startswith("/actions/workflows/9/runs?"):
            return {"workflow_runs": [deepcopy(self.run)], "total_count": 1}
        if path.startswith("/actions/workflows/"):
            return {"id": 9, "path": self.path}
        if path == "/pulls/3":
            return deepcopy(self.pull)
        if path == "/actions/runs/7/attempts/2/jobs?per_page=100":
            return {"jobs": deepcopy(self.jobs), "total_count": len(self.jobs)}
        if path == f"/git/commits/{MERGE}":
            return deepcopy(self.commit)
        if path.startswith("/contents/"):
            return deepcopy(self.blobs[path.split("?ref=")[1]])
        if path == f"/commits/{MERGE}/check-runs?filter=all&per_page=100":
            return {"check_runs": deepcopy(self.checks), "total_count": len(self.checks)}
        if path == "/check-runs":
            self.writes.append(deepcopy(body))
            check = dict(body, id=len(self.checks) + 1, app={"id": reporter.APP_ID})
            self.checks.append(check)
            return deepcopy(check)
        if path.startswith("/check-runs/"):
            return deepcopy(next(c for c in self.checks if c["id"] == int(path.rsplit("/", 1)[1])))
        raise AssertionError(f"unexpected API request: {path}")


@pytest.mark.parametrize("workflow", reporter.POLICIES)
def test_reports_exact_results_and_reconciles_repeated_delivery(workflow):
    api = FakeAPI(workflow)
    api.run["pull_requests"] = []  # Observed in the real run API; marker binds the PR.
    result = reporter.report(api.event, TRUST, api)
    assert result == dict(merge=MERGE, run=7, attempt=2,
                          contexts=list(reporter.POLICIES[workflow][1]))
    assert {b["name"] for b in api.writes} == set(result["contexts"])
    assert all(b["head_sha"] == MERGE and b["conclusion"] == "success" for b in api.writes)
    assert reporter.report(api.event, TRUST, api) == result
    assert len(api.writes) == len(result["contexts"])


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped", "neutral"])
def test_non_success_never_becomes_green(conclusion):
    api = FakeAPI()
    api.jobs[0]["conclusion"] = conclusion
    reporter.report(api.event, TRUST, api)
    assert api.writes[0]["conclusion"] == "failure"
    assert api.writes[1]["conclusion"] == "success"


@pytest.mark.parametrize("target,key,value", [
    ("event", "action", "requested"),
    ("run", "id", 8),
    ("run", "run_attempt", 3),
    ("run", "event", "push"),
    ("run", "status", "in_progress"),
    ("run", "head_repository", {"id": 43}),
    ("run", "repository", {"id": 43}),
    ("run", "name", "Impostor"),
    ("run", "path", ".github/workflows/fake.yml"),
    ("run", "workflow_id", 99),
    ("run", "head_sha", "../evil"),
    ("pull", "number", 4),
    ("pull", "state", "closed"),
    ("pull", "merge_commit_sha", BASE),
    ("pull", "head", {"sha": BASE, "repo": {"id": 42}}),
    ("pull", "base", {"ref": "other", "repo": {"id": 42}, "sha": BASE}),
    ("commit", "sha", BASE),
    ("commit", "parents", [{"sha": HEAD}, {"sha": BASE}]),
])
def test_refuses_mismatched_authority_before_writing(target, key, value):
    api = FakeAPI()
    getattr(api, target)[key] = value
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert api.writes == []


@pytest.mark.parametrize("case", ["missing_marker", "duplicate_marker", "invalid_marker",
                                 "missing_job", "duplicate_job", "job_running", "job_foreign",
                                 "job_head", "job_unknown", "marker_failed", "partial_jobs",
                                 "partial_checks", "head_policy", "merge_policy", "policy_type"])
def test_refuses_incomplete_or_untrusted_evidence(case):
    api = FakeAPI()
    if case == "missing_marker":
        api.jobs.pop()
    elif case == "duplicate_marker":
        api.jobs.append(deepcopy(api.jobs[-1]))
    elif case == "invalid_marker":
        api.jobs[-1]["name"] = "merge-result ../../candidate"
    elif case == "missing_job":
        api.jobs.pop(0)
    elif case == "duplicate_job":
        api.jobs.append(deepcopy(api.jobs[0]))
    elif case == "job_running":
        api.jobs[0]["status"] = "in_progress"
    elif case == "job_foreign":
        api.jobs[0]["run_id"] = 99
    elif case == "job_head":
        api.jobs[0]["head_sha"] = BASE
    elif case == "job_unknown":
        api.jobs[0]["conclusion"] = "novel"
    elif case == "marker_failed":
        api.jobs[-1]["conclusion"] = "failure"
    elif case == "partial_jobs":
        api.overrides["/actions/runs/7/attempts/2/jobs?per_page=100"] = {
            "jobs": api.jobs, "total_count": len(api.jobs) + 1}
    elif case == "partial_checks":
        api.overrides[f"/commits/{MERGE}/check-runs?filter=all&per_page=100"] = {
            "check_runs": [], "total_count": 101}
    elif case in ("head_policy", "merge_policy"):
        api.blobs[HEAD if case == "head_policy" else MERGE]["sha"] = BASE
    elif case == "policy_type":
        api.blobs[HEAD]["type"] = "symlink"
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert api.writes == []


def test_new_attempt_during_snapshot_prevents_reporting():
    api = FakeAPI()

    def racing(path, body=None):
        if path == "/actions/runs/7" and api.run_reads:
            api.run["run_attempt"] = 3
        return api(path, body)

    with pytest.raises(reporter.Refused, match="attempt changed"):
        reporter.report(api.event, TRUST, racing)
    assert not api.writes


@pytest.mark.parametrize("key,value", [("id", 8), ("run_attempt", 3)])
def test_wrong_run_identity_stops_before_reading_candidate(key, value):
    api = FakeAPI()
    api.run[key] = value
    with pytest.raises(reporter.Refused, match="superseded attempt"):
        reporter.report(api.event, TRUST, api)
    assert len(api.calls) == 1


def test_malformed_head_stops_before_pr_lookup():
    api = FakeAPI()
    api.run["head_sha"] = "../foreign"
    with pytest.raises(reporter.Refused, match="PR head identity"):
        reporter.report(api.event, TRUST, api)
    assert not any(path.startswith("/pulls/") for path, _ in api.calls)


@pytest.mark.parametrize("field", ["repository", "run", "attempt"])
def test_invalid_event_id_stops_before_network(field):
    api = FakeAPI()
    if field == "repository":
        api.repo["id"] = False
    else:
        api.event["workflow_run"]["id" if field == "run" else "run_attempt"] = False
    with pytest.raises(reporter.Refused, match="identity"):
        reporter.report(api.event, TRUST, api)
    assert api.calls == []


def test_invalid_creation_identity_is_not_used_as_readback_route():
    api = FakeAPI()

    def corrupt(path, body=None):
        value = api(path, body)
        if path == "/check-runs":
            value["id"] = True
        return value

    with pytest.raises(reporter.Refused, match="created check identity"):
        reporter.report(api.event, TRUST, corrupt)
    assert len(api.writes) == 1


@pytest.mark.parametrize("case", ["newer", "truncated", "wrong_head"])
def test_old_label_run_cannot_overwrite_newer_run_results(case):
    api = FakeAPI()
    runs = [deepcopy(api.run)]
    if case == "newer":
        runs.append(dict(api.run, id=8))
    elif case == "wrong_head":
        runs[0]["head_sha"] = BASE
    api.overrides[f"/actions/workflows/9/runs?event=pull_request&head_sha={HEAD}&per_page=100"] = {
        "workflow_runs": runs, "total_count": len(runs) + (case == "truncated")}
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


def test_partial_uncertain_publication_is_reconciled_without_replay():
    api = FakeAPI()
    api.overrides["/check-runs/2"] = OSError("response lost")
    with pytest.raises(OSError):
        reporter.report(api.event, TRUST, api)
    assert len(api.writes) == 2
    api.overrides.clear()
    reporter.report(api.event, TRUST, api)
    assert len(api.writes) == 3


@pytest.mark.parametrize("change", ["producer", "conclusion", "head", "duplicate"])
def test_existing_conflicting_report_is_not_reused_or_overwritten(change):
    api = FakeAPI()
    reporter.report(api.event, TRUST, api)
    if change == "duplicate":
        api.checks.append(deepcopy(api.checks[0]))
    elif change == "producer":
        api.checks[0]["app"]["id"] = 999
    else:
        api.checks[0]["head_sha" if change == "head" else "conclusion"] = BASE if change == "head" else "failure"
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert len(api.writes) == 3


def test_workflow_separates_write_credential_from_candidate_code():
    text = (ROOT / ".github/workflows/merge-checks.yml").read_text()
    assert "workflow_run:" in text and "types: [completed]" in text
    assert "ref: ${{ github.sha }}" in text and "persist-credentials: false" in text
    assert "python3 -I .github/scripts/report-merge-checks.py" in text
    assert "checks: write" in text and "permissions: {}" in text
    assert "head.sha" not in text and "download-artifact@" not in text and "cache@" not in text
    for workflow, _ in reporter.POLICIES.values():
        source = (ROOT / workflow).read_text()
        assert "checks: write" not in source
        marker = source.split("  merge-result:\n", 1)[1].split("\n\n", 1)[0]
        assert "name: merge-result ${{ github.event.pull_request.number }} ${{ github.sha }}" in marker
        assert "permissions: {}" in marker and "uses:" not in marker


def test_transport_refuses_redirects():
    with pytest.raises(reporter.Refused, match="redirect"):
        reporter.NoRedirect().redirect_request(None, None, None, None, None)


@pytest.mark.parametrize("repository", ["../evil", "o/r/extra", "https://evil/x", "o/r?token=x"])
def test_transport_refuses_unbounded_repository(repository):
    with pytest.raises(reporter.Refused):
        reporter.API(repository, "fixture-token")


@pytest.mark.parametrize("path", ["https://evil.test/path", "/../tokens"])
def test_transport_refuses_unbounded_path(path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("invalid paths must not reach the network")

    monkeypatch.setattr(reporter.urllib.request, "build_opener", no_network)
    with pytest.raises(reporter.Refused):
        reporter.API("o/r", "fixture-token")(path)


@pytest.mark.parametrize("case,expected", [
    ("trigger", "wrong reporter trigger"),
    ("repository", "reporter repository mismatch"),
])
def test_command_refuses_wrong_platform_context_without_leaking_token(tmp_path, case, expected):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"action": "requested", "repository": {"full_name": "foreign/r"}}))
    env = dict(os.environ, GITHUB_EVENT_PATH=str(event), GITHUB_SHA=TRUST,
               GITHUB_EVENT_NAME="push" if case == "trigger" else "workflow_run",
               GITHUB_REPOSITORY="o/r", GITHUB_TOKEN="fixture-secret-do-not-print")
    result = subprocess.run([sys.executable, "-I", str(SCRIPT)], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 1
    assert expected in result.stdout
    assert "fixture-secret" not in result.stdout + result.stderr
