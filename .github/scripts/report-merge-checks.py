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
import urllib.request


POLICIES = {
    "CI": (".github/workflows/ci.yml", ("test (3.11)", "test (3.12)", "service-image")),
    "Agent PR Review (advisory)": (".github/workflows/agent-review.yml", ("classify",)),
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
    require(run["name"] in POLICIES, "unknown workflow")
    path, contexts = POLICIES[run["name"]]
    workflow = api(f"/actions/workflows/{path.rsplit('/', 1)[1]}")
    require(run["path"] == path and workflow["path"] == path
            and run["workflow_id"] == workflow["id"], "workflow identity")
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
            and run_id == max(r["id"] for r in runs), "superseded source run")
    for job in selected[:-1]:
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
        require(check["app"]["id"] == APP_ID
                and all(check.get(k) == v for k, v in body.items()), "check readback mismatch")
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
