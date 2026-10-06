"""Copy authenticated job results onto their tested merge, from trusted main.

The source workflows have no write token. A separate metadata job records
github.sha in its server-side name. No candidate artifacts or code are used.
Workflow edits are refused: the head and merge policy blobs must equal the
reporter's trusted default-branch blob. This is evidence, not merge authority.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from urllib.parse import quote
import urllib.request


POLICIES = {
    "CI": (".github/workflows/ci.yml", ("test (3.11)", "test (3.12)", "service-image")),
    "Agent PR Review (advisory)": (".github/workflows/agent-review.yml", ("classify",)),
}
# GitHub may leave a skipped matrix job's name expression unevaluated. Bind
# that exact server representation to its ignored name; never evaluate it.
IGNORED_NAME_CONDITION = "github.event.action == 'labeled' && github.event.label.name != 'ci:recheck'"
IGNORED_JOB_EXPRESSIONS = {
    f"{IGNORED_NAME_CONDITION} && '{ignored}' || {normal}": ignored
    for ignored, normal in {
        "ignored-merge-result": "format('merge-result {0} {1}', github.event.pull_request.number, github.sha)",
        "ignored-test": "format('test ({0})', matrix.python-version)",
        "ignored-service-image": "'service-image'",
        "ignored-classify": "'classify'",
        "ignored-review": "format('review ({0}, {1})', matrix.lens, matrix.model)",
    }.items()
}

APP_ID = 15368
SHA = re.compile(r"[0-9a-f]{40}")


class Refused(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def integer(value):
    return type(value) is int and value > 0


def sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def require_current_base(repo, expected, api):
    ref = api("/git/ref/heads/" + quote(repo["default_branch"], safe=""))
    obj = ref.get("object")
    require(ref.get("ref") == "refs/heads/" + repo["default_branch"]
            and isinstance(obj, dict) and obj.get("type") == "commit"
            and sha(expected) and obj.get("sha") == expected, "stale test merge")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Refused("API redirect refused")


class API:
    def __init__(self, repository, token):
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repository),
                "repository")
        self.root = f"https://api.github.com/repos/{repository}"
        self.token = token

    def __call__(self, path, body=None):
        require(path.startswith("/") and ".." not in path, "API path")
        request = urllib.request.Request(
            self.root + path, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"},
        )
        # No write retries. A later invocation reconciles external_id first.
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            return json.load(response)


def ignored_label_run(run, workflow, head, repo_id, api):
    """Ignore only server-recorded skipped jobs, never a title alone.

    The reporting path already binds this head's workflow blob to trusted
    policy. Each newer ignored run must bind to that same head and workflow.
    """
    if run.get("display_title") != "Ignored label event":
        return False
    require(integer(run["id"]) and integer(run["run_attempt"])
            and run["head_sha"] == head and run["status"] == "completed"
            and run["event"] == "pull_request" and run["workflow_id"] == workflow["id"]
            and run["path"] == workflow["path"]
            and run["repository"]["id"] == repo_id and run["head_repository"]["id"] == repo_id,
            "ignored run binding")
    reading = api(f"/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
    jobs = reading["jobs"]
    require(type(jobs) is list and 0 < len(jobs) < 100
            and len(jobs) == reading["total_count"], "incomplete ignored jobs")
    expected = ({"ignored-merge-result", "ignored-test", "ignored-service-image"}
                if workflow["path"] == POLICIES["CI"][0] else
                {"ignored-merge-result", "ignored-classify", "ignored-review"})
    names = [IGNORED_JOB_EXPRESSIONS.get(j["name"], j["name"]) for j in jobs]
    require(set(names) == expected
            and all(names.count(n) == 1 or (n == "ignored-test" and names.count(n) == 2)
                    for n in expected)
            and all(j["run_id"] == run["id"] and j["head_sha"] == head
                    and j["status"] == "completed" and j["conclusion"] == "skipped" for j in jobs),
            "ignored jobs not proven skipped")
    current = api(f"/actions/runs/{run['id']}")
    require(all(current[k] == run[k] for k in
                ("id", "run_attempt", "head_sha", "status", "workflow_id", "display_title")),
            "ignored attempt changed")
    return True


def report(event, trusted_sha, api):
    require(event.get("action") == "completed" and sha(trusted_sha), "reporter event")
    repo, trigger = event["repository"], event["workflow_run"]
    require(integer(repo["id"]) and integer(trigger["id"]), "repository/run identity")
    run_id, attempt = trigger["id"], trigger["run_attempt"]
    require(integer(attempt), "attempt identity")
    run = api(f"/actions/runs/{run_id}")
    require(run["id"] == run_id and run["run_attempt"] == attempt, "superseded attempt")
    require(run["repository"]["id"] == repo["id"]
            and run["head_repository"]["id"] == repo["id"], "source repository")
    require(run["event"] == "pull_request" and run["status"] == "completed", "source event")
    # A run's name is its rendered run-name, not the workflow's identity.
    # Resolve only an allowlisted path, then bind its authenticated workflow.
    policies_by_path = {path: (name, contexts) for name, (path, contexts) in POLICIES.items()}
    path = run["path"]
    require(path in policies_by_path, "unknown workflow")
    name, contexts = policies_by_path[path]
    workflow = api(f"/actions/workflows/{path.rsplit('/', 1)[1]}")
    require(workflow["path"] == path and workflow["name"] == name
            and integer(run["workflow_id"]) and integer(workflow["id"])
            and run["workflow_id"] == workflow["id"], "workflow identity")
    require(sha(run["head_sha"]), "PR head identity")
    if ignored_label_run(run, workflow, run["head_sha"], repo["id"], api):
        return {"run": run_id, "attempt": attempt, "ignored_label": True}
    jobs_reading = api(f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = jobs_reading["jobs"]
    require(type(jobs) is list and len(jobs) == jobs_reading["total_count"]
            and len(jobs) < 100, "incomplete job list")
    markers = [j for j in jobs if j["name"].startswith("merge-result ")]
    require(len(markers) == 1, "missing or duplicate merge marker")
    marker = markers[0]
    match = re.fullmatch(r"merge-result ([1-9][0-9]{0,9}) ([0-9a-f]{40})", marker["name"])
    require(match is not None, "malformed merge marker")
    number, merge, head = int(match[1]), match[2], run["head_sha"]
    require(sha(head), "PR head identity")
    pull = api(f"/pulls/{number}")
    require(pull["number"] == number and pull["state"] == "open"
            and pull["base"]["ref"] == repo["default_branch"]
            and pull["base"]["repo"]["id"] == repo["id"]
            and pull["head"]["repo"]["id"] == repo["id"]
            and pull["head"]["sha"] == head, "stale or foreign PR")
    require(pull["merge_commit_sha"] == merge, "stale merge marker")
    require_current_base(repo, pull["base"]["sha"], api)
    commit = api(f"/git/commits/{merge}")
    require(commit["sha"] == merge
            and [p["sha"] for p in commit["parents"]] == [pull["base"]["sha"], head],
            "merge parents")
    # Do not promote candidate YAML into trusted reporting authority. Comparing
    # the head too prevents a forged marker from pointing at an innocent commit.
    blobs = [api(f"/contents/{path}?ref={ref}") for ref in (trusted_sha, head, merge)]
    require(all(b["type"] == "file" and b["path"] == path and sha(b["sha"]) for b in blobs)
            and len({b["sha"] for b in blobs}) == 1, "untrusted workflow policy")
    selected = []
    for name in (*contexts, marker["name"]):
        rows = [j for j in jobs if j["name"] == name]
        require(len(rows) == 1, "missing or duplicate required job")
        job = rows[0]
        require(job["run_id"] == run_id and job["head_sha"] == head
                and job["status"] == "completed", "job binding or status")
        require(job["conclusion"] in {"success", "failure", "cancelled", "timed_out",
                                       "skipped", "neutral", "action_required", "stale"},
                "unknown job conclusion")
        selected.append(job)
    require(marker["conclusion"] == "success", "merge marker failed")
    existing = api(f"/commits/{merge}/check-runs?filter=all&per_page=100")
    require(len(existing["check_runs"]) == existing["total_count"]
            and existing["total_count"] < 100, "incomplete check list")
    current = api(f"/actions/runs/{run_id}")
    require(current["run_attempt"] == attempt and current["status"] == "completed",
            "attempt changed before reporting")
    recent = api(f"/actions/workflows/{workflow['id']}/runs"
                 f"?event=pull_request&head_sha={head}&per_page=100")
    runs = recent["workflow_runs"]
    require(len(runs) == recent["total_count"] and 0 < len(runs) < 100,
            "incomplete source run list")
    require(all(integer(r["id"]) and r["head_sha"] == head for r in runs)
            and any(r["id"] == run_id for r in runs), "source run identity")
    newer = [r for r in runs if r["id"] > run_id]
    require(len(newer) <= 10, "too many newer label runs")
    require(all(ignored_label_run(r, workflow, head, repo["id"], api) for r in newer),
            "superseded source run")
    for job in selected[:-1]:
        # Recheck after collecting evidence and before each effect or reuse.
        # GitHub offers no atomic base-ref condition on check-run creation.
        require_current_base(repo, pull["base"]["sha"], api)
        name = job["name"]
        external = f"merge-result:{run_id}:{attempt}:{name}"
        body = dict(name=name, head_sha=merge, status="completed", external_id=external,
                    conclusion="success" if job["conclusion"] == "success" else "failure",
                    details_url=f"https://github.com/{repo['full_name']}/actions/runs/{run_id}")
        matches = [c for c in existing["check_runs"] if c.get("external_id") == external]
        require(len(matches) <= 1, "duplicate report")
        if matches:
            check = matches[0]
        else:
            created = api("/check-runs", body)
            require(integer(created["id"]), "created check identity")
            check = api(f"/check-runs/{created['id']}")
        # Actions rewrites details_url to its own check page. It is a display
        # link; the producer, result, merge SHA and external identity bind proof.
        require(check["app"]["id"] == APP_ID
                and all(check.get(k) == v for k, v in body.items()
                        if k != "details_url"), "check readback mismatch")
    return {"merge": merge, "run": run_id, "attempt": attempt, "contexts": list(contexts)}


if __name__ == "__main__":
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        require(os.environ["GITHUB_EVENT_NAME"] == "workflow_run", "wrong reporter trigger")
        require(event["repository"]["full_name"] == os.environ["GITHUB_REPOSITORY"],
                "reporter repository mismatch")
        print(json.dumps(report(event, os.environ["GITHUB_SHA"],
                                API(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])) ))
    except Exception as exc:
        # Do not print remote responses, request headers or event payloads.
        print(f"Merge-check report refused: {exc if isinstance(exc, Refused) else type(exc).__name__}")
        raise SystemExit(1) from None
