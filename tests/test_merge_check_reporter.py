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
        self.workflow = {"id": 9, "path": path, "name": workflow}
        self.run = dict(id=7, run_attempt=2, repository=self.repo, head_repository=self.repo,
                        event="pull_request", status="completed", name=workflow,
                        path=path, workflow_id=9, pull_requests=[{"number": 3}], head_sha=HEAD)
        self.pull = dict(number=3, state="open", merge_commit_sha=MERGE,
                         base={"ref": "main", "repo": self.repo, "sha": BASE},
                         head={"repo": self.repo, "sha": HEAD})
        self.jobs = [dict(name=n, run_id=7, head_sha=HEAD, status="completed", conclusion="success")
                     for n in (*names, "merge-result 3 " + MERGE)]
        self.commit = {"sha": MERGE, "parents": [{"sha": BASE}, {"sha": HEAD}]}
        self.base_ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": BASE}}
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
            return deepcopy(self.workflow)
        if path == "/pulls/3":
            return deepcopy(self.pull)
        if path == "/actions/runs/7/attempts/2/jobs?per_page=100":
            return {"jobs": deepcopy(self.jobs), "total_count": len(self.jobs)}
        if path == "/git/ref/heads/" + reporter.quote(self.repo["default_branch"], safe=""):
            return deepcopy(self.base_ref)
        if path == f"/git/commits/{MERGE}":
            return deepcopy(self.commit)
        if path.startswith("/contents/"):
            return deepcopy(self.blobs[path.split("?ref=")[1]])
        if path == f"/commits/{MERGE}/check-runs?filter=all&per_page=100":
            return {"check_runs": deepcopy(self.checks), "total_count": len(self.checks)}
        if path == "/check-runs":
            self.writes.append(deepcopy(body))
            check = dict(body, id=len(self.checks) + 1, app={"id": reporter.APP_ID})
            # Actions rewrites details_url to the check page (live PR135).
            check["details_url"] = check["html_url"] = (
                f"https://github.com/o/r/runs/{check['id']}"
            )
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


@pytest.mark.parametrize("workflow", reporter.POLICIES)
def test_platform_rewritten_details_url_is_informational(workflow):
    api = FakeAPI(workflow)
    result = reporter.report(api.event, TRUST, api)
    assert len(api.writes) == len(reporter.POLICIES[workflow][1])
    assert all(c["details_url"] == c["html_url"] for c in api.checks)
    assert all(b["details_url"] == "https://github.com/o/r/actions/runs/7"
               for b in api.writes)
    assert all(c["details_url"] != b["details_url"]
               for c, b in zip(api.checks, api.writes, strict=True))
    assert reporter.report(api.event, TRUST, api) == result
    assert len(api.writes) == len(result["contexts"])


@pytest.mark.parametrize("field,value", [
    ("name", "unrelated"), ("head_sha", BASE), ("status", "in_progress"),
    ("conclusion", "failure"), ("external_id", "foreign"),
    ("app", {"id": 999}),
])
def test_rewritten_url_does_not_relax_result_identity(field, value):
    api = FakeAPI()

    def corrupt(path, body=None):
        result = api(path, body)
        if path == "/check-runs/1":
            result[field] = value
        return result

    with pytest.raises(reporter.Refused, match="check readback mismatch"):
        reporter.report(api.event, TRUST, corrupt)
    assert len(api.writes) == 1


@pytest.mark.parametrize("workflow", reporter.POLICIES)
@pytest.mark.parametrize("run_name", ["Required PR checks", "Untrusted display title"])
def test_run_display_name_does_not_select_workflow_authority(workflow, run_name):
    # PR135 runs37448652336/37448652407 both returned the rendered run-name.
    api = FakeAPI(workflow)
    api.run.update(name=run_name, display_title=run_name)
    result = reporter.report(api.event, TRUST, api)
    assert set(result["contexts"]) == set(reporter.POLICIES[workflow][1])
    assert {c["name"] for c in api.writes} == set(result["contexts"])
    assert all(c["head_sha"] == MERGE for c in api.writes)


@pytest.mark.parametrize("workflow", reporter.POLICIES)
@pytest.mark.parametrize("field,value", [
    ("path", ".github/workflows/ci.yml/../other.yml"),
    ("path", ".github/workflows/ci.yml@refs/heads/main"),
    ("workflow_id", 99),
])
def test_rendered_run_title_cannot_bypass_workflow_identity(workflow, field, value):
    api = FakeAPI(workflow)
    api.run.update(name="Required PR checks", display_title="Required PR checks")
    api.run[field] = value
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


@pytest.mark.parametrize("identity", [True, 0, -1, 9.0, "9", None])
def test_matching_non_integer_workflow_identities_are_refused(identity):
    api = FakeAPI()
    api.run["workflow_id"] = api.workflow["id"] = identity
    with pytest.raises(reporter.Refused, match="workflow identity"):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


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
    ("run", "path", ".github/workflows/fake.yml"),
    ("run", "workflow_id", 99),
    ("run", "workflow_id", True),
    ("workflow", "id", True),
    ("workflow", "path", ".github/workflows/fake.yml"),
    ("workflow", "name", "Impostor"),
    ("workflow", "name", "Agent PR Review (advisory)"),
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


@pytest.mark.parametrize("change", ["producer", "conclusion", "head", "name", "status", "duplicate"])
def test_existing_conflicting_report_is_not_reused_or_overwritten(change):
    api = FakeAPI()
    reporter.report(api.event, TRUST, api)
    if change == "duplicate":
        api.checks.append(deepcopy(api.checks[0]))
    elif change == "producer":
        api.checks[0]["app"]["id"] = 999
    else:
        field, value = {"head": ("head_sha", BASE), "conclusion": ("conclusion", "failure"),
                        "name": ("name", "unrelated"), "status": ("status", "in_progress")}[change]
        api.checks[0][field] = value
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
        assert "format('merge-result {0} {1}', github.event.pull_request.number, github.sha)" in marker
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


def ignored_fixture(api, run_id=8):
    run = dict(api.run, id=run_id, display_title='Ignored label event')
    names = (['ignored-merge-result', 'ignored-test', 'ignored-service-image']
             if api.path == reporter.POLICIES['CI'][0] else
             ['ignored-merge-result', 'ignored-classify', 'ignored-review'])
    jobs = [dict(name=n, run_id=run_id, head_sha=HEAD, status='completed', conclusion='skipped')
            for n in names]
    reading = {'jobs': jobs, 'total_count': len(jobs)}
    api.overrides[f'/actions/runs/{run_id}'] = run
    api.overrides[f'/actions/runs/{run_id}/attempts/2/jobs?per_page=100'] = reading
    api.overrides[f'/actions/workflows/9/runs?event=pull_request&head_sha={HEAD}&per_page=100'] = {
        'workflow_runs': [api.run, run], 'total_count': 2}
    return run, reading


@pytest.mark.parametrize('workflow', reporter.POLICIES)
def test_newer_proven_ignored_label_preserves_required_report(workflow):
    api = FakeAPI(workflow)
    ignored_fixture(api)
    result = reporter.report(api.event, TRUST, api)
    assert set(result['contexts']) == set(reporter.POLICIES[workflow][1])
    assert len(api.writes) == len(result['contexts'])
    assert all(c['head_sha'] == MERGE and c['conclusion'] == 'success' for c in api.writes)


@pytest.mark.parametrize('workflow', reporter.POLICIES)
def test_ignored_delivery_is_a_noop_and_never_creates_required_checks(workflow):
    api = FakeAPI(workflow)
    ignored_fixture(api, 7)
    assert reporter.report(api.event, TRUST, api) == {'run': 7, 'attempt': 2, 'ignored_label': True}
    assert not api.writes


@pytest.mark.parametrize("workflow", reporter.POLICIES)
@pytest.mark.parametrize("delivery", ["own", "newer"])
def test_rendered_ignored_run_name_preserves_skipped_job_proof(workflow, delivery):
    api = FakeAPI(workflow)
    api.run.update(name="Required PR checks", display_title="Required PR checks")
    run, reading = ignored_fixture(api, 7 if delivery == "own" else 8)
    run["name"] = "Ignored label event"
    raw_names = {v: k for k, v in reporter.IGNORED_JOB_EXPRESSIONS.items()}
    for job in reading["jobs"]:
        job["name"] = raw_names[job["name"]]
    result = reporter.report(api.event, TRUST, api)
    if delivery == "own":
        assert result == {"run": 7, "attempt": 2, "ignored_label": True}
        assert not api.writes
    else:
        assert set(result["contexts"]) == set(reporter.POLICIES[workflow][1])
        assert len(api.writes) == len(result["contexts"])


@pytest.mark.parametrize('field,value', [
    ('id', True), ('run_attempt', True), ('head_sha', BASE), ('status', 'queued'),
    ('event', 'push'), ('workflow_id', 99), ('path', '.github/workflows/other.yml'),
    ('repository', {'id': 99}), ('head_repository', {'id': 99}),
])
def test_ignored_run_binding_must_be_proven_before_old_ci_is_used(field, value):
    api = FakeAPI()
    run, _ = ignored_fixture(api)
    run[field] = value
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


@pytest.mark.parametrize('field,value', [
    ('run_id', 99), ('head_sha', BASE), ('status', 'in_progress'),
    ('conclusion', 'success'), ('conclusion', 'failure'), ('name', 'service-image'),
])
def test_ignored_jobs_must_all_be_skipped_and_bound(field, value):
    api = FakeAPI()
    _, reading = ignored_fixture(api)
    reading['jobs'][0][field] = value
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


@pytest.mark.parametrize('case', ['empty', 'truncated', 'full_page', 'duplicate', 'missing', 'forged_title'])
def test_ignored_job_set_must_be_complete(case):
    api = FakeAPI()
    _, reading = ignored_fixture(api)
    if case == 'empty':
        reading['jobs'] = []
    elif case == 'truncated':
        reading['total_count'] += 1
    elif case == 'full_page':
        reading['jobs'] *= 40
        reading['total_count'] = len(reading['jobs'])
    elif case == 'duplicate':
        reading['jobs'].append(deepcopy(reading['jobs'][0]))
        reading['total_count'] += 1
    elif case == 'missing':
        reading['jobs'].pop()
        reading['total_count'] -= 1
    else:
        reading['jobs'] = [dict(j, run_id=8) for j in api.jobs]
        reading['total_count'] = len(reading['jobs'])
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


def test_ignored_run_rerun_during_read_is_refused():
    api = FakeAPI()
    run, _ = ignored_fixture(api)
    api.overrides['/actions/runs/8'] = dict(run, run_attempt=3)
    with pytest.raises(reporter.Refused, match='ignored attempt changed'):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


@pytest.mark.parametrize('missing', [True, False])
def test_ignored_run_cannot_hide_a_missing_source_or_unbounded_history(missing):
    api = FakeAPI()
    run, _ = ignored_fixture(api)
    runs = [run] if missing else [api.run] + [ignored_fixture(api, n)[0] for n in range(8, 19)]
    api.overrides[f'/actions/workflows/9/runs?event=pull_request&head_sha={HEAD}&per_page=100'] = {
        'workflow_runs': runs, 'total_count': len(runs)}
    with pytest.raises(reporter.Refused):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


def test_ignored_delivery_rejects_malformed_head_identity():
    api = FakeAPI()
    run, reading = ignored_fixture(api, 7)
    run['head_sha'] = 'bad'
    for job in reading['jobs']:
        job['head_sha'] = 'bad'
    with pytest.raises(reporter.Refused, match='PR head identity'):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


@pytest.mark.parametrize('workflow', reporter.POLICIES)
@pytest.mark.parametrize('representation', ['raw', 'mixed'])
def test_live_skipped_name_representation_preserves_ignored_run_proof(workflow, representation):
    api = FakeAPI(workflow)
    _, reading = ignored_fixture(api)
    raw_names = {v: k for k, v in reporter.IGNORED_JOB_EXPRESSIONS.items()}
    for job in reading['jobs']:
        if representation == 'raw' or job['name'] in {'ignored-review', 'ignored-test'}:
            job['name'] = raw_names[job['name']]
    result = reporter.report(api.event, TRUST, api)
    assert len(api.writes) == len(result['contexts'])
    assert all(c['conclusion'] == 'success' for c in api.writes)


@pytest.mark.parametrize('change', ['label', 'tail', 'prefix'])
def test_raw_skipped_name_near_miss_is_not_accepted(change):
    api = FakeAPI('Agent PR Review (advisory)')
    _, reading = ignored_fixture(api)
    raw = next(k for k, v in reporter.IGNORED_JOB_EXPRESSIONS.items() if v == 'ignored-review')
    if change == 'label':
        raw = raw.replace('ci:recheck', 'ci:recheck-other')
    elif change == 'tail':
        raw = raw.replace('matrix.model', 'matrix.other')
    else:
        raw = 'prefix ' + raw
    reading['jobs'][-1]['name'] = raw
    with pytest.raises(reporter.Refused, match='ignored jobs not proven skipped'):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


@pytest.mark.parametrize("workflow", reporter.POLICIES)
def test_cached_pr_and_test_merge_cannot_hide_a_new_live_base(workflow):
    api = FakeAPI(workflow)
    api.base_ref["object"]["sha"] = "f" * 40
    with pytest.raises(reporter.Refused, match="stale test merge"):
        reporter.report(api.event, TRUST, api)
    assert not api.writes
    assert not any(path.startswith("/git/commits/") for path, _ in api.calls)


@pytest.mark.parametrize("field,value", [
    ("ref", "refs/heads/other"), ("object", None), ("object", {}),
    ("object", {"type": "tag", "sha": BASE}),
    ("object", {"type": "commit", "sha": "not-a-sha"}),
])
def test_live_base_near_misses_refuse_reporting(field, value):
    api = FakeAPI()
    api.base_ref[field] = value
    with pytest.raises(reporter.Refused, match="stale test merge"):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


def test_malformed_matching_base_sha_is_not_accepted():
    api = FakeAPI()
    api.pull["base"]["sha"] = api.base_ref["object"]["sha"] = "invalid"
    api.commit["parents"][0]["sha"] = "invalid"
    with pytest.raises(reporter.Refused, match="stale test merge"):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


@pytest.mark.parametrize("phase,writes", [("collecting", 0), ("reporting", 1), ("reuse", 3)])
def test_live_base_move_stops_next_report_or_reuse(phase, writes):
    api = FakeAPI()
    if phase == "reuse":
        reporter.report(api.event, TRUST, api)

    def move(path, body=None):
        result = api(path, body)
        if ((phase in {"collecting", "reuse"} and path.startswith("/contents/"))
                or (phase == "reporting" and path == "/check-runs")):
            api.base_ref["object"]["sha"] = "f" * 40
        return result

    with pytest.raises(reporter.Refused, match="stale test merge"):
        reporter.report(api.event, TRUST, move)
    assert len(api.writes) == writes


def test_base_ref_read_failure_prevents_reporting():
    api = FakeAPI()
    api.overrides['/git/ref/heads/main'] = TimeoutError('lost')
    with pytest.raises(TimeoutError):
        reporter.report(api.event, TRUST, api)
    assert not api.writes


def test_default_branch_with_slash_uses_one_encoded_ref_route():
    api = FakeAPI()
    api.repo['default_branch'] = api.pull['base']['ref'] = 'release/main'
    api.base_ref['ref'] = 'refs/heads/release/main'
    reporter.report(api.event, TRUST, api)
    assert any(path == '/git/ref/heads/release%2Fmain' for path, _ in api.calls)
