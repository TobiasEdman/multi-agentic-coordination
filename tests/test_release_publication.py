"""Offline validation of scripts/publish_release.py (task 0091, release 0.7.8).

Nothing here reaches a network, a real App key or GitHub. Sequence tests
inject ``FakeGitHub`` at the transport seam, under the real client, so URL
construction, the route allowlist, status and shape validation, write-once
guards and the durable journal all run for real. Transport tests drive the
real urllib opener through a fake socket, so the exact request bytes (host,
headers, binary upload body) are observed as they would leave the process.

The groups follow Codex's publication-route review (offline_validation_required):
preflight and startup, HTTP construction, sequence and attribution, failure
and durability, interruption, independent verification and mutant
discrimination. The mutation runner at the end re-applies each named mutant
to a temporary copy of the module, so every kill claim is reproducible here.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import http.client
import importlib.util
import inspect
import io
import json
import os
import re
import signal
import ssl
import stat
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "publish_release.py"
SPEC = importlib.util.spec_from_file_location("publish_release_under_test", MODULE_PATH)
pr = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = pr  # dataclasses resolve their module through sys.modules
assert SPEC.loader is not None
SPEC.loader.exec_module(pr)

OWNER = "TobiasEdman"
FULL = OWNER + "/multi-agentic"
REPO_ID = 1222489521
NODE = "R_kgDOSyntheticNode"
APP_ID = 2000001
INSTALLATION_ID = 90000001
SLUG = "multi-agentic-coordinator"
BOT = SLUG + "[bot]"
BOT_ID = 322525577
VERSION = "0.7.8"
TAG = "v" + VERSION
SOURCE = "0123456789abcdef0123456789abcdef01234567"
LATEST_ID, LATEST_TAG = 406649065, "v0.7.7"
JWT = "synthetic.offline.jwt"
TOKEN = "ghs_SyntheticOfflineInstallationToken"
KEY = b"-----BEGIN SYNTHETIC PRIVATE KEY-----\noffline\n-----END SYNTHETIC PRIVATE KEY-----\n"
FLAGS = SimpleNamespace(optimize=0, isolated=1, dont_write_bytecode=1)
WHEEL = "multi_agentic-0.7.8-py3-none-any.whl"
CONTENT_TYPES = {WHEEL: "application/octet-stream", "toolchain-lock.json": "application/json",
                 "SHA256SUMS": "text/plain"}
SECRETS = (TOKEN.encode(), JWT.encode(), b"SYNTHETIC PRIVATE KEY")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def default_files() -> dict[str, bytes]:
    # Every byte value, CR/LF and NUL: the upload must not be text-mangled.
    return {WHEEL: bytes(range(256)) * 64 + b"\r\n\x00tail",
            "toolchain-lock.json": b'{"version": "0.7.8"}\n',
            "SHA256SUMS": b"synthetic sums\n"}


# --------------------------------------------------------------------------
# Bundle, plan and review fixtures (built through the real --write-plan).
# --------------------------------------------------------------------------

@dataclass
class Bundle:
    tmp: Path
    bundle: Path
    state: Path
    plan_path: Path
    files: dict[str, bytes]
    notes: str

    def plan(self) -> dict:
        return json.loads(self.plan_path.read_text())

    def write_plan(self, plan: dict) -> None:
        self.plan_path.write_text(json.dumps(plan, indent=2))

    def rebind(self, *, verdict: str = "PASS", publisher: str | None = None) -> None:
        """Write a fresh detached review that binds the current plan core."""
        plan = self.plan()
        plan.pop("review", None)
        review = {"schema": pr.REVIEW_SCHEMA, "verdict": verdict,
                  "plan_core_sha256": pr.plan_core_sha256(plan),
                  "publisher_sha256": publisher or plan["publisher"]["sha256"],
                  "reviewer": "offline-test"}
        path = self.bundle / "publication-review.json"
        if path.exists():
            path.unlink()
        data = json.dumps(review).encode()
        path.write_bytes(data)
        plan["review"] = {"path": "publication-review.json", "sha256": sha(data)}
        self.write_plan(plan)


def make_bundle(tmp_path: Path, *, make_latest: str = "true",
                latest_before: tuple[int, str] | None = (LATEST_ID, LATEST_TAG)) -> Bundle:
    tmp = tmp_path.resolve()
    bundle, state = tmp / "bundle", tmp / "state"
    bundle.mkdir(mode=0o755)
    state.mkdir(mode=0o700)
    files = default_files()
    for name, data in files.items():
        (bundle / name).write_bytes(data)
    notes = "multi-agentic %s\n\nSource commit: `%s`.\n" % (VERSION, SOURCE)
    (bundle / "release-notes.md").write_text(notes)
    template = {
        "schema": pr.PLAN_SCHEMA,
        "repository": {"full_name": FULL, "id": REPO_ID, "source_branch": "main"},
        "app": {"id": APP_ID, "slug": SLUG, "installation_id": INSTALLATION_ID,
                "bot_login": BOT, "bot_id": BOT_ID},
        "release": {"tag": TAG, "version": VERSION, "target_commitish": SOURCE,
                    "title": "Agentic Task " + VERSION, "notes": {"path": "release-notes.md"},
                    "make_latest": make_latest,
                    "latest_before": None if latest_before is None
                    else {"id": latest_before[0], "tag": latest_before[1]}},
        "bundle_dir": str(bundle), "state_dir": str(state),
        "assets": [{"name": name, "path": name, "content_type": CONTENT_TYPES[name]}
                   for name in files],
    }
    template_path = tmp / "template.json"
    template_path.write_text(json.dumps(template))
    plan_path = tmp / "plan.json"
    code = pr.main(["--write-plan", "--template", str(template_path), "--out", str(plan_path)],
                   flags=FLAGS)
    assert code == 0
    result = Bundle(tmp, bundle, state, plan_path, files, notes)
    result.rebind()
    return result


def fake_encoder(payload, key, algorithm):
    assert algorithm == "RS256" and key == KEY and payload["iss"] == str(APP_ID)
    assert 0 < payload["exp"] - payload["iat"] <= 600
    return JWT


def run(bundle: Bundle, mode: str, capsys, *, transport=None, key_reader=None,
        fsync=None, env=None) -> tuple[int, dict]:
    """Sequence runs inject the key; the real pre-marker checks have their own tests."""
    capsys.readouterr()
    code = pr.main(["--plan", str(bundle.plan_path), "--" + mode], transport=transport,
                   key_reader=key_reader or (lambda _env: KEY), jwt_encoder=fake_encoder,
                   flags=FLAGS, env={} if env is None else env, fsync=fsync,
                   key_check=lambda _env: None, tls_check=lambda: None)
    return code, json.loads(capsys.readouterr().out)


# --------------------------------------------------------------------------
# A stateful fake GitHub at the transport seam.
# --------------------------------------------------------------------------

def json_reply(status: int, payload) -> pr.Reply:
    body = b"" if payload is None else json.dumps(payload).encode()
    return pr.Reply(status, {"content-type": "application/json; charset=utf-8"}, body)


def phase_of(label: str) -> str:
    return {"create": "draft"}.get(label, label)


WRITES = ("token", "create", "publish", "revoke")


class FakeGitHub:
    """GitHub for one repository, with fault injection keyed by request label.

    Labels name the operation (``create``, ``upload:<name>``, ``release`` ...);
    ``label#n`` targets the n-th call of that label.
    """

    def __init__(self) -> None:
        self.log: list[tuple[str, str, dict, bytes | None, str]] = []
        self.counts: Counter[str] = Counter()
        self.releases = {LATEST_ID: self._release(LATEST_ID, LATEST_TAG, draft=False,
                                                  body="older", name="Agentic Task 0.7.7",
                                                  target="f" * 40)}
        self.tags = {LATEST_TAG: "f" * 40}
        self.latest_id: int | None = LATEST_ID
        self.padding: list[dict] = []
        self.next_release, self.next_asset = 900001, 700001
        self.uploaded: dict[str, bytes] = {}
        self.publish_bodies: list[dict] = []
        self.lose: set[str] = set()         # effect applied, response lost
        self.lose_before: set[str] = set()  # lost before any effect
        self.interrupt: set[str] = set()
        self.status: dict[str, int] = {}
        self.edit: dict[str, object] = {}   # label -> fn(payload) -> payload
        self.after: dict[str, object] = {}  # label -> fn(fake), after the effect
        self.on_request = None

    def labels(self) -> list[str]:
        return [entry[4] for entry in self.log]

    @staticmethod
    def _release(rid, tag, *, draft, body, name, target):
        return {"id": rid, "tag_name": tag, "target_commitish": target, "name": name,
                "body": body, "draft": draft, "prerelease": False, "immutable": False,
                "author": {"login": BOT, "id": BOT_ID, "type": "Bot"},
                "upload_url": "https://uploads.github.com/repos/%s/releases/%d/assets"
                              "{?name,label}" % (FULL, rid),
                "html_url": "https://github.com/%s/releases/tag/%s"
                            % (FULL, "untagged-0123" if draft else tag),
                "published_at": None if draft else "2026-10-01T00:00:00Z", "assets": []}

    def label(self, method: str, parts) -> str:
        if parts.netloc == "uploads.github.com":
            return "upload:" + parse_qs(parts.query)["name"][0]
        path, prefix = parts.path, "/repos/" + FULL
        fixed = {"/app": "app", "/app/installations/%d" % INSTALLATION_ID: "installation",
                 "/installation/token": "revoke", prefix: "repo",
                 prefix + "/releases/latest": "latest"}
        if path in fixed:
            return fixed[path]
        if path.endswith("/access_tokens"):
            return "token"
        rest = path[len(prefix):]
        for start, name in (("/git/commits/", "commit"), ("/compare/", "compare"),
                            ("/git/ref/tags/", "tag_ref"), ("/releases/tags/", "by_tag")):
            if rest.startswith(start):
                return name
        if rest == "/releases":
            return "list" if method == "GET" else "create"
        if rest.endswith("/assets"):
            return "assets"
        if rest.startswith("/releases/"):
            return "publish" if method == "PATCH" else "release"
        raise AssertionError(method + " " + path)

    def view(self, release: dict) -> dict:
        return copy.deepcopy(release)

    def send(self, method, url, headers, body, *, timeout, wall, limit):
        parts = urlsplit(url)
        label = self.label(method, parts)
        self.log.append((method, url, dict(headers), body, label))
        self.counts[label] += 1
        targets = (label, "%s#%d" % (label, self.counts[label]))
        if self.on_request:
            self.on_request(label)
        for target in targets:
            if target in self.interrupt:
                raise KeyboardInterrupt
            if target in self.lose_before:
                raise pr.TransportError("timeout")
            if target in self.status:
                return json_reply(self.status[target], {"message": "synthetic"})
        expected = JWT if label in ("app", "installation", "token") else TOKEN
        if headers.get("Authorization") != "Bearer " + expected:
            return json_reply(401, {"message": "Bad credentials"})
        status, payload = self.route(method, label, parts, headers, body)
        for target in targets:
            if target in self.edit:
                payload = self.edit[target](copy.deepcopy(payload))
            if target in self.after:
                self.after[target](self)
            if target in self.lose:
                raise pr.TransportError("connection_reset")
        return json_reply(status, payload)

    def route(self, method, label, parts, headers, body):
        query = parse_qs(parts.query)
        tail = parts.path.rsplit("/", 1)[1]
        if label == "app":
            return 200, {"id": APP_ID, "slug": SLUG, "name": "Coordinator"}
        if label == "installation":
            return 200, {"id": INSTALLATION_ID, "app_id": APP_ID, "app_slug": SLUG,
                         "account": {"login": OWNER, "id": 1}, "suspended_at": None}
        if label == "token":
            assert json.loads(body) == {"permissions": {"contents": "write", "metadata": "read"},
                                        "repository_ids": [REPO_ID]}
            return 201, {"token": TOKEN, "expires_at": iso(time.time() + 3600),
                         "permissions": {"contents": "write", "metadata": "read"},
                         "repository_selection": "selected",
                         "repositories": [{"id": REPO_ID, "full_name": FULL, "node_id": NODE}]}
        if label == "revoke":
            return 204, None
        if label == "repo":
            return 200, {"id": REPO_ID, "full_name": FULL, "node_id": NODE, "private": True}
        if label == "commit":
            return (200, {"sha": SOURCE}) if tail == SOURCE else (404, {"message": "No commit"})
        if label == "compare":
            return 200, {"status": "identical", "ahead_by": 0, "behind_by": 0,
                         "merge_base_commit": {"sha": SOURCE}, "files": []}
        if label == "tag_ref":
            if tail not in self.tags:
                return 404, {"message": "Not Found"}
            return 200, {"ref": "refs/tags/" + tail,
                         "object": {"type": "commit", "sha": self.tags[tail]}}
        if label == "by_tag":
            for release in self.releases.values():
                if release["tag_name"] == tail and not release["draft"]:
                    return 200, self.view(release)
            return 404, {"message": "Not Found"}
        if label == "latest":
            if self.latest_id is None:
                return 404, {"message": "Not Found"}
            return 200, self.view(self.releases[self.latest_id])
        if label == "list":
            page, per = int(query["page"][0]), int(query["per_page"][0])
            items = [self.view(r) for r in sorted(self.releases.values(), key=lambda r: -r["id"])]
            items += self.padding
            return 200, items[(page - 1) * per:page * per]
        if label == "release":
            release = self.releases.get(int(tail))
            return (200, self.view(release)) if release else (404, {"message": "Not Found"})
        if label == "assets":
            rid = int(parts.path.split("/")[-2])
            return 200, copy.deepcopy(self.releases[rid]["assets"])
        if label == "create":
            request = json.loads(body)
            assert request == {"tag_name": TAG, "target_commitish": SOURCE,
                               "name": "Agentic Task " + VERSION, "body": request["body"],
                               "draft": True, "prerelease": False,
                               "generate_release_notes": False}
            rid, self.next_release = self.next_release, self.next_release + 1
            self.releases[rid] = self._release(rid, TAG, draft=True, body=request["body"],
                                               name=request["name"], target=SOURCE)
            return 201, self.view(self.releases[rid])
        if label.startswith("upload:"):
            release = self.releases[int(parts.path.split("/")[-2])]
            name = query["name"][0]
            assert headers["Content-Length"] == str(len(body))
            if any(asset["name"] == name for asset in release["assets"]):
                return 422, {"message": "already_exists"}
            asset = {"id": self.next_asset, "name": name, "label": "", "state": "uploaded",
                     "size": len(body), "content_type": headers["Content-Type"],
                     "digest": "sha256:" + sha(body),
                     "uploader": {"login": BOT, "id": BOT_ID, "type": "Bot"}}
            self.next_asset += 1
            release["assets"].append(asset)
            self.uploaded[name] = body
            return 201, copy.deepcopy(asset)
        if label == "publish":
            request = json.loads(body)
            self.publish_bodies.append(request)
            release = self.releases[int(tail)]
            release.update(draft=False, published_at="2026-10-23T12:00:00Z",
                           html_url="https://github.com/%s/releases/tag/%s" % (FULL, TAG))
            self.tags.setdefault(TAG, release["target_commitish"])
            if request["make_latest"] == "true":
                self.latest_id = release["id"]
            return 200, self.view(release)
        raise AssertionError(label)


UPLOADS = ["upload:" + name for name in default_files()]
HAPPY = (["app", "installation", "token", "repo", "commit", "compare", "tag_ref", "by_tag",
          "list", "latest", "create", "release"] + UPLOADS
         + ["release", "assets",                                  # inventory
            "release", "assets", "tag_ref", "list", "latest",     # immediately before PATCH
            "publish",
            "release", "assets", "by_tag", "tag_ref", "latest",   # published readback
            "revoke"])


def receipt_of(bundle: Bundle) -> dict:
    return json.loads((bundle.state / pr.RECEIPT).read_text())


def journal_of(bundle: Bundle) -> list[dict]:
    return [json.loads(line) for line in (bundle.state / pr.JOURNAL).read_text().splitlines()]


def assert_no_secrets(bundle: Bundle, output: dict) -> None:
    blobs = [json.dumps(output).encode()]
    blobs += [path.read_bytes() for path in bundle.state.iterdir()]
    for blob in blobs:
        for secret in SECRETS:
            assert secret not in blob


def writes_after(labels: list[str], label: str) -> list[str]:
    tail = labels[labels.index(label) + 1:]
    return [x for x in tail if x in WRITES[:3] or x.startswith("upload:")]


# --------------------------------------------------------------------------
# Group 1: preflight and startup. No secret read, no network, no state write.
# --------------------------------------------------------------------------

def _plan_edit(fn, *, rebind=True):
    def apply(bundle: Bundle) -> None:
        plan = bundle.plan()
        fn(plan, bundle)
        bundle.write_plan(plan)
        if rebind:
            bundle.rebind()
    return apply


def _replace_file(name, data_fn):
    def apply(bundle: Bundle) -> None:
        path = bundle.bundle / name
        data = data_fn(path.read_bytes())
        path.unlink()
        path.write_bytes(data)
    return apply


def _symlink(bundle: Bundle) -> None:
    path = bundle.bundle / "SHA256SUMS"
    copy_path = bundle.tmp / "outside-copy"
    copy_path.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(copy_path)


def _fifo(bundle: Bundle) -> None:
    path = bundle.bundle / "SHA256SUMS"
    path.unlink()
    os.mkfifo(path)


def _notes_alias(plan: dict, bundle: Bundle) -> None:
    data = (bundle.bundle / "release-notes.md").read_bytes()
    plan["assets"].append({"name": "release-notes.md", "path": "release-notes.md",
                           "size": len(data), "sha256": sha(data), "content_type": "text/plain"})


def _extra_asset_file(plan: dict, bundle: Bundle) -> None:
    data = b"unreviewed\n"
    (bundle.bundle / "extra.bin").write_bytes(data)
    plan["assets"].append({"name": "extra.bin", "path": "extra.bin", "size": len(data),
                           "sha256": sha(data), "content_type": "application/octet-stream"})


def _drop_review(bundle: Bundle) -> None:
    plan = bundle.plan()
    del plan["review"]
    bundle.write_plan(plan)


PREFLIGHT_CASES = {
    "asset_hash": (_replace_file("toolchain-lock.json", lambda d: d.replace(b"0.7.8", b"0.7.9")),
                   "asset_hash_mismatch"),
    "asset_size": (_replace_file("SHA256SUMS", lambda d: d + b"x"), "asset_size_mismatch"),
    "notes_tamper": (_replace_file("release-notes.md", lambda d: d.replace(b"Source", b"Sorce")),
                     "notes_hash_mismatch"),
    "review_tamper": (_replace_file("publication-review.json", lambda d: d + b" "),
                      "review_hash_mismatch"),
    "title_after_review": (_plan_edit(lambda p, b: p["release"].update(
        title="Agentic Task 0.7.8 (edited)"), rebind=False), "review_plan_mismatch"),
    "asset_added_after_review": (_plan_edit(_extra_asset_file, rebind=False),
                                 "review_plan_mismatch"),
    "latest_after_review": (_plan_edit(lambda p, b: p["release"].update(make_latest="false"),
                                       rebind=False), "review_plan_mismatch"),
    "source_not_in_notes": (_plan_edit(lambda p, b: p["release"].update(
        target_commitish="f" * 40)), "notes_do_not_name_source"),
    "tag_version": (_plan_edit(lambda p, b: p["release"].update(tag="v0.7.9")),
                    "plan_tag_version_mismatch"),
    "wheel_version": (_plan_edit(lambda p, b: p["release"].update(
        tag="v0.7.9", version="0.7.9", title="Agentic Task 0.7.9")), "asset_version_mismatch"),
    "latest_policy": (_plan_edit(lambda p, b: p["release"].update(make_latest=True)),
                      "plan_latest_policy_invalid"),
    "latest_false_unanchored": (_plan_edit(lambda p, b: p["release"].update(
        make_latest="false", latest_before=None)), "plan_latest_policy_invalid"),
    "missing_file": (lambda b: (b.bundle / "SHA256SUMS").unlink(),
                     "bundle_path_unsafe_or_missing"),
    "duplicate_basename": (_plan_edit(lambda p, b: p["assets"].append(dict(p["assets"][1]))),
                           "asset_name_duplicate"),
    "case_alias_basename": (_plan_edit(lambda p, b: p["assets"].append(
        dict(p["assets"][2], name="sha256sums", path="sha256sums"))), "asset_name_duplicate"),
    "unsafe_basename": (_plan_edit(lambda p, b: p["assets"][2].update(
        name=".SHA256SUMS", path=".SHA256SUMS")), "asset_name_unsafe"),
    "path_escape": (_plan_edit(lambda p, b: p["assets"][2].update(path="../state/SHA256SUMS")),
                    "path_escape_refused"),
    "symlink": (_symlink, "bundle_path_unsafe_or_missing"),
    "special_file": (_fifo, "special_file_refused"),
    "hardlink": (lambda b: os.link(b.bundle / "SHA256SUMS", b.tmp / "alias"),
                 "file_owner_mode_or_links_unsafe"),
    "group_writable": (lambda b: (b.bundle / "SHA256SUMS").chmod(0o664),
                       "file_owner_mode_or_links_unsafe"),
    "file_alias": (_plan_edit(_notes_alias), "duplicate_file_alias"),
    "publisher_bytes": (_plan_edit(lambda p, b: p["publisher"].update(sha256="0" * 64)),
                        "publisher_bytes_mismatch"),
    "runtime": (_plan_edit(lambda p, b: p["publisher"]["runtime"].update(python="2.7.18")),
                "publisher_runtime_mismatch"),
    "state_not_private": (lambda b: b.state.chmod(0o755), "state_dir_unsafe"),
    "state_not_empty": (lambda b: (b.state / "leftover").write_text("x"), "state_dir_not_empty"),
    "review_missing": (_drop_review, "review_binding_missing"),
    "review_not_pass": (lambda b: b.rebind(verdict="NEEDS_CHANGES"), "review_verdict_not_pass"),
    "review_other_publisher": (lambda b: b.rebind(publisher="1" * 64),
                               "review_publisher_mismatch"),
    "unknown_key": (_plan_edit(lambda p, b: p.update(extra=1)), "plan_schema_invalid"),
    "bool_repository_id": (_plan_edit(lambda p, b: p["repository"].update(id=True)),
                           "plan_repository_invalid"),
    "bot_login": (_plan_edit(lambda p, b: p["app"].update(bot_login="someone")),
                  "plan_app_invalid"),
}


class NoNetwork:
    def __init__(self, calls: list) -> None:
        self.calls = calls

    def send(self, *args, **kwargs):
        self.calls.append("network")
        raise AssertionError("network reached during preflight refusal")


@pytest.mark.parametrize("case", sorted(PREFLIGHT_CASES))
def test_preflight_refusals_precede_secrets_network_and_state(tmp_path, capsys, case):
    bundle = make_bundle(tmp_path)
    mutate, expected = PREFLIGHT_CASES[case]
    mutate(bundle)
    before = sorted(os.listdir(bundle.state))
    calls: list[str] = []

    def key_reader(env):
        calls.append("secret")
        raise AssertionError("secret read during preflight refusal")

    for mode in ("preflight", "publish"):
        code, out = run(bundle, mode, capsys, transport=NoNetwork(calls), key_reader=key_reader,
                        env={pr.KEY_ENV: str(bundle.tmp / "must-not-be-read.pem")})
        assert (code, out["ready"], out["error"]) == (pr.EXIT_REFUSED, False, expected)
    assert calls == []
    assert sorted(os.listdir(bundle.state)) == before
    if case == "review_missing":
        # The refusal names the digest a reviewer must bind.
        assert out["plan_core_sha256"] == pr.plan_core_sha256(bundle.plan())


def test_preflight_reports_the_frozen_tuple(tmp_path, capsys):
    bundle = make_bundle(tmp_path)
    code, out = run(bundle, "preflight", capsys, transport=NoNetwork([]))
    plan = bundle.plan()
    assert code == 0 and out["ready"] is True
    assert out["plan_core_sha256"] == pr.plan_core_sha256(plan)
    assert out["publisher_sha256"] == sha(MODULE_PATH.read_bytes()) == plan["publisher"]["sha256"]
    assert [(a["name"], a["size"], a["sha256"]) for a in out["assets"]] == [
        (name, len(data), sha(data)) for name, data in default_files().items()]
    assert plan["publisher"]["runtime"] == pr.current_runtime()
    assert os.listdir(bundle.state) == []


@pytest.mark.parametrize("flags, expected", [
    (SimpleNamespace(optimize=1, isolated=1, dont_write_bytecode=1), "optimized_startup_refused"),
    (SimpleNamespace(optimize=0, isolated=0, dont_write_bytecode=1), "isolated_startup_required"),
    (SimpleNamespace(optimize=0, isolated=1, dont_write_bytecode=0),
     "bytecode_writes_must_be_disabled"),
])
def test_unsafe_startup_flags_refused(tmp_path, capsys, flags, expected):
    bundle = make_bundle(tmp_path)
    capsys.readouterr()
    calls: list[str] = []
    code = pr.main(["--plan", str(bundle.plan_path), "--publish"], transport=NoNetwork(calls),
                   key_reader=lambda env: calls.append("secret"), flags=flags, env={})
    assert code == pr.EXIT_REFUSED
    assert json.loads(capsys.readouterr().out)["error"] == expected
    assert calls == [] and os.listdir(bundle.state) == []


def test_real_interpreter_startup_flags(tmp_path):
    bundle = make_bundle(tmp_path)

    def start(*flags: str) -> tuple[int, dict]:
        result = subprocess.run(
            [sys.executable, *flags, str(MODULE_PATH), "--plan", str(bundle.plan_path),
             "--preflight"], capture_output=True, text=True, timeout=120,
            env={"PATH": os.environ.get("PATH", ""), "HOME": str(bundle.tmp)})
        return result.returncode, json.loads(result.stdout)

    assert start("-O", "-I", "-B") == (2, {"ready": False, "error": "optimized_startup_refused"})
    assert start("-B") == (2, {"ready": False, "error": "isolated_startup_required"})
    code, out = start("-I", "-B")
    assert code == 0 and out["ready"] is True


@pytest.mark.parametrize("argv", [
    [], ["--publish"], ["--plan", "PLAN"], ["--plan", "PLAN", "--publish", "--publish"],
    ["--plan", "PLAN", "--plan", "PLAN", "--publish"],
    ["--plan", "PLAN", "--publish", "--reconcile"],
    ["--plan=PLAN", "--publish"], ["--pla", "PLAN", "--publish"], ["--plan", "--publish"],
    ["--plan", "PLAN", "--publish", "--verbose"], ["--plan", "PLAN", "--publish", "extra"],
    ["--write-plan", "--plan", "PLAN"], ["--plan", "PLAN", "--template", "PLAN", "--publish"],
])
def test_cli_grammar_rejects_unknown_duplicate_and_ambiguous_options(tmp_path, capsys, argv):
    bundle = make_bundle(tmp_path)
    capsys.readouterr()
    calls: list[str] = []
    argv = [str(bundle.plan_path) if token == "PLAN" else token for token in argv]
    code = pr.main(argv, transport=NoNetwork(calls), key_reader=lambda env: calls.append("x"),
                   flags=FLAGS, env={})
    assert code == pr.EXIT_REFUSED
    assert json.loads(capsys.readouterr().out)["error"].startswith("usage_")
    assert calls == [] and os.listdir(bundle.state) == []


def test_write_plan_refuses_hand_supplied_digests_and_existing_output(tmp_path, capsys):
    bundle = make_bundle(tmp_path)
    template = json.loads((bundle.tmp / "template.json").read_text())
    template["assets"][0]["sha256"] = "0" * 64
    hand = bundle.tmp / "hand-template.json"
    hand.write_text(json.dumps(template))
    capsys.readouterr()
    assert pr.main(["--write-plan", "--template", str(hand), "--out",
                    str(bundle.tmp / "new-plan.json")], flags=FLAGS) == pr.EXIT_REFUSED
    assert json.loads(capsys.readouterr().out)["error"] == "template_invalid"
    assert pr.main(["--write-plan", "--template", str(bundle.tmp / "template.json"), "--out",
                    str(bundle.plan_path)], flags=FLAGS) == pr.EXIT_REFUSED
    assert json.loads(capsys.readouterr().out)["error"] == "plan_write_failed"


def test_private_key_reader_requires_owner_only_regular_file(tmp_path):
    keys = tmp_path.resolve() / "keys"
    keys.mkdir(mode=0o700)
    key = keys / "app.pem"
    key.write_bytes(b"-----BEGIN RSA PRIVATE KEY-----\nsynthetic\n-----END RSA PRIVATE KEY-----\n")
    key.chmod(0o600)
    assert pr.read_private_key({pr.KEY_ENV: str(key)}).startswith(b"-----BEGIN")

    def refused(env) -> str:
        with pytest.raises(pr.Refusal) as caught:
            pr.read_private_key(env)
        return caught.value.code

    assert refused({}) == "private_key_path_unset"
    assert refused({pr.KEY_ENV: "keys/app.pem"}) == "private_key_dir_path_not_canonical"
    link = keys / "link.pem"
    link.symlink_to(key)
    assert refused({pr.KEY_ENV: str(link)}) == "file_path_not_canonical"
    link.unlink()
    key.chmod(0o640)
    assert refused({pr.KEY_ENV: str(key)}) == "file_owner_mode_or_links_unsafe"
    key.chmod(0o600)
    keys.chmod(0o750)
    assert refused({pr.KEY_ENV: str(key)}) == "private_key_dir_unsafe"
    keys.chmod(0o700)
    key.write_bytes(b"not a key")
    assert refused({pr.KEY_ENV: str(key)}) == "private_key_not_pem"


def test_default_encoder_mints_an_rs256_app_jwt():
    jwt = pytest.importorskip("jwt")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    now = time.time()
    value = pr.mint_app_jwt(APP_ID, pem, pr.default_jwt_encoder, now)
    claims = jwt.decode(value, private.public_key(), algorithms=["RS256"])
    assert claims["iss"] == str(APP_ID)
    assert claims["iat"] == int(now) - 60 and claims["exp"] == int(now) + 540


# --------------------------------------------------------------------------
# Group 2: the real urllib opener, over a fake socket.
# --------------------------------------------------------------------------

class FakeSocket:
    def __init__(self, reply) -> None:
        self.reply = reply
        self.sent = bytearray()

    def sendall(self, data) -> None:
        self.sent += data

    def makefile(self, *args, **kwargs):
        if isinstance(self.reply, BaseException):
            raise self.reply  # the request was sent; its response never arrives
        return io.BytesIO(self.reply)

    def close(self) -> None:
        pass


def connection_class(reply, record: list):
    class FakeConnection(http.client.HTTPSConnection):
        def __init__(self, host, *args, **kwargs):
            super().__init__(host, *args, **kwargs)
            record.append(self)

        def connect(self):
            self.sock = self.fake = FakeSocket(reply)

    return FakeConnection


def raw_reply(status: int, body: bytes, *, content_type: str = "application/json",
              reason: str = "OK", length: int | None = None) -> bytes:
    head = "HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n" % (
        status, reason, content_type, len(body) if length is None else length)
    return head.encode() + body


def parse_request(raw: bytes) -> tuple[str, str, dict, bytes]:
    head, _, body = bytes(raw).partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    method, target, _version = lines[0].split(" ")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return method, target, headers, body


def real_client(tmp_path, reply, record):
    bundle = make_bundle(tmp_path)
    plan = pr.parse_plan(bundle.plan())
    transport = pr.UrllibTransport(connection_class=connection_class(reply, record),
                                   context_factory=lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    return bundle, pr.GitHubClient(plan, transport)


def test_real_transport_ignores_proxies_and_ambient_credentials(tmp_path, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    monkeypatch.setenv("GH_TOKEN", "ambient-gh-token")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-github-token")
    record: list = []
    _, client = real_client(tmp_path, raw_reply(200, json.dumps({"id": REPO_ID}).encode()),
                            record)
    assert client.repository(TOKEN) == {"id": REPO_ID}
    (connection,) = record
    assert (connection.host, connection.port, connection._tunnel_host) == (
        "api.github.com", 443, None)
    method, target, headers, body = parse_request(connection.fake.sent)
    assert (method, target, body) == ("GET", "/repos/" + FULL, b"")
    assert headers["host"] == "api.github.com"
    assert headers["authorization"] == "Bearer " + TOKEN
    assert headers["x-github-api-version"] == pr.API_VERSION
    assert "proxy-authorization" not in headers and b"ambient" not in connection.fake.sent


def test_real_transport_uploads_the_exact_snapshot_bytes(tmp_path):
    record: list = []
    bundle, _ = real_client(tmp_path, b"", [])
    prepared = pr.prepare(str(bundle.plan_path), mode="preflight", script_path=str(MODULE_PATH))
    spec, data = prepared.assets[0]
    asset = {"id": 1, "name": spec.name, "state": "uploaded", "size": spec.size}
    transport = pr.UrllibTransport(
        connection_class=connection_class(raw_reply(201, json.dumps(asset).encode()), record),
        context_factory=lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    client = pr.GitHubClient(prepared.plan, transport)
    client.bind_release(900001)
    assert client.upload(TOKEN, spec, data) == asset
    (connection,) = record
    method, target, headers, body = parse_request(connection.fake.sent)
    assert method == "POST" and connection.host == "uploads.github.com"
    assert target == "/repos/%s/releases/900001/assets?name=%s" % (FULL, WHEEL)
    assert headers["host"] == "uploads.github.com"
    assert headers["content-type"] == "application/octet-stream"
    assert headers["content-length"] == str(spec.size) == str(len(body))
    assert body == bundle.files[WHEEL] and sha(body) == spec.sha256


@pytest.mark.parametrize("url", [
    "https://evil.example/app", "http://api.github.com/app", "https://api.github.com:8443/app",
    "https://user:pw@api.github.com/app", "https://api.github.com.evil.example/app",
    "https://API.github.com/app", "https://api.github.com//evil.example/x",
    "https://uploads.github.com/repos/../x", "https://api.github.com/app#frag",
])
def test_transport_refuses_foreign_urls_before_connecting(url):
    record: list = []
    transport = pr.UrllibTransport(connection_class=connection_class(b"", record),
                                   context_factory=lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    with pytest.raises(pr.Refusal) as caught:
        transport.send("GET", url, {}, None, timeout=1, wall=1, limit=1024)
    assert caught.value.code == "url_not_allowed" and record == []


def test_client_route_allowlist_has_no_delete_or_foreign_repository(tmp_path):
    record: list = []
    _, client = real_client(tmp_path, b"", record)
    for method, base, path in (
            ("DELETE", pr.API, "/repos/%s/releases/1" % FULL),
            ("DELETE", pr.API, "/repos/%s/releases/assets/1" % FULL),
            ("PATCH", pr.API, "/repos/%s/releases/assets/1" % FULL),
            ("GET", pr.API, "/repos/someone/else"),
            ("POST", pr.UPLOADS, "/repos/someone/else/releases/1/assets?name=x"),
            ("POST", pr.API, "/repos/%s/git/refs" % FULL)):
        with pytest.raises(pr.Refusal) as caught:
            client._exchange(method, base, path, auth=TOKEN)
        assert caught.value.code == "route_not_allowed"
    assert record == []


def test_redirect_is_returned_and_refused_never_followed(tmp_path):
    record: list = []
    reply = (b"HTTP/1.1 302 Found\r\nLocation: https://evil.example/\r\n"
             b"Content-Length: 0\r\n\r\n")
    _, client = real_client(tmp_path, reply, record)
    with pytest.raises(pr.Refusal) as caught:
        client.repository(TOKEN)
    assert caught.value.code == "redirect_refused" and len(record) == 1


BAD_REPLIES = {
    "oversized": (raw_reply(200, b"[" + b"0," * pr.MAX_RESPONSE_BYTES + b"0]"),
                  "transport_failed"),
    "truncated": (raw_reply(200, b'{"id": 1}', length=200), "transport_failed"),
    "malformed": (raw_reply(200, b"{not json"), "malformed_json"),
    "duplicate_key": (raw_reply(200, b'{"id": 1, "id": 2}'), "malformed_json"),
    "non_finite": (raw_reply(200, b'{"id": NaN}'), "malformed_json"),
    "wrong_shape": (raw_reply(200, b"[1]"), "unexpected_shape"),
    "wrong_type": (raw_reply(200, b"{}", content_type="text/html"), "unexpected_content_type"),
    "server_error": (raw_reply(500, b"{}", reason="Error"), "unexpected_status"),
    "garbage": (b"garbage\r\n\r\n", "transport_failed"),
    "lost": (TimeoutError("synthetic"), "transport_failed"),
}


@pytest.mark.parametrize("case", sorted(BAD_REPLIES))
def test_bad_replies_refuse_reads_and_make_writes_uncertain(tmp_path, case):
    reply, read_code = BAD_REPLIES[case]
    record: list = []
    _, client = real_client(tmp_path, reply, record)
    with pytest.raises(pr.Refusal) as caught:
        client.repository(TOKEN)
    assert caught.value.code == read_code
    with pytest.raises(pr.Uncertain):
        client.create_draft(TOKEN, "notes")
    # The write left the process exactly once, and is never resent.
    assert parse_request(record[-1].fake.sent)[0] == "POST"
    with pytest.raises(pr.Refusal) as caught:
        client.create_draft(TOKEN, "notes")
    assert caught.value.code == "write_replay_refused" and len(record) == 2


def test_definitive_4xx_on_write_is_rejected_not_uncertain(tmp_path):
    record: list = []
    _, client = real_client(tmp_path, raw_reply(422, b'{"message": "x"}', reason="Unprocessable"),
                            record)
    with pytest.raises(pr.Rejected):
        client.create_draft(TOKEN, "notes")


def test_tls_context_trusts_compiled_store_not_environment(tmp_path, monkeypatch):
    compiled = tmp_path / "compiled.pem"
    compiled.write_text("synthetic")
    ambient = tmp_path / "ambient.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(ambient))
    monkeypatch.setattr(pr.ssl, "get_default_verify_paths", lambda: ssl.DefaultVerifyPaths(
        str(ambient), None, "SSL_CERT_FILE", str(compiled), "SSL_CERT_DIR",
        str(tmp_path / "absent")))
    loaded = []
    monkeypatch.setattr(pr.ssl.SSLContext, "load_verify_locations",
                        lambda self, cafile=None, capath=None, cadata=None:
                        loaded.append((cafile, capath)))
    context = pr.tls_context()
    assert loaded == [(str(compiled), None)]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


# --------------------------------------------------------------------------
# Group 3: sequence and attribution.
# --------------------------------------------------------------------------

def test_happy_path_performs_exactly_the_expected_requests(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_OK, out
    assert fake.labels() == HAPPY
    assert out["outcome"] == "published_verified" and out["receipt_persisted"] is True
    assert out["cleanup"]["token"] == "token_revoked" and out["uncertain_phases"] == []
    assert fake.uploaded == bundle.files
    assert fake.publish_bodies == [{"tag_name": TAG, "target_commitish": SOURCE, "draft": False,
                                    "prerelease": False, "make_latest": "true"}]
    assert fake.latest_id == out["effects"]["release_id"] == 900001
    assert receipt_of(bundle) == {k: v for k, v in out.items() if k != "receipt_persisted"}
    assert sorted(os.listdir(bundle.state)) == sorted(
        [pr.MARKER, pr.JOURNAL, pr.RECEIPT, "draft-readback.json", "published-readback.json"])
    events = [(e["event"], e["phase"]) for e in journal_of(bundle)]
    for phase in ["token", "draft", *UPLOADS, "publish"]:
        assert events.index(("intent", phase)) + 1 == events.index(("confirmed", phase))
    # Independent verification stays separate from this route's own readback.
    assert out["independent_download_verification"] == "required_before_task_completion"
    assert "not an installed" in out["route"]
    assert_no_secrets(bundle, out)
    for method, url, headers, _body, label in fake.log:
        assert urlsplit(url).hostname in ("api.github.com", "uploads.github.com")
        assert (method == "DELETE") == (label == "revoke")


def test_make_latest_false_preserves_the_existing_latest(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path, make_latest="false"), FakeGitHub()
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_OK and fake.labels() == HAPPY
    assert fake.publish_bodies[0]["make_latest"] == "false"
    assert fake.latest_id == LATEST_ID == out["facts"]["latest_after"]


def _bad_url(payload):
    payload["upload_url"] = payload["upload_url"].replace(FULL, "someone/else")
    return payload


DRAFT_CASES = {
    "author_login": lambda p: {**p, "author": {**p["author"], "login": "TobiasEdman"}},
    "author_id": lambda p: {**p, "author": {**p["author"], "id": 1}},
    "author_type": lambda p: {**p, "author": {**p["author"], "type": "User"}},
    "source": lambda p: {**p, "target_commitish": "main"},
    "tag": lambda p: {**p, "tag_name": "v0.7.9"},
    "body": lambda p: {**p, "body": p["body"] + "!"},
    "title": lambda p: {**p, "name": "Other"},
    "prerelease": lambda p: {**p, "prerelease": True},
    "not_draft": lambda p: {**p, "draft": False},
    "id_string": lambda p: {**p, "id": str(p["id"])},
    "upload_url_repository": _bad_url,
    "upload_url_host": lambda p: {**p, "upload_url": p["upload_url"].replace(
        "uploads.github.com", "uploads.evil.example")},
    "assets_present": lambda p: {**p, "assets": [{"name": "x"}]},
}


@pytest.mark.parametrize("case", sorted(DRAFT_CASES))
def test_wrong_draft_from_create_is_uncertain_and_nothing_follows(tmp_path, capsys, case):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["create"] = DRAFT_CASES[case]
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_UNCERTAIN and out["uncertain_phases"] == ["draft"]
    labels = fake.labels()
    assert labels[labels.index("create") + 1:] == ["revoke"]
    assert not [x for x in labels if x.startswith("upload:")] and "publish" not in labels


@pytest.mark.parametrize("case", sorted(DRAFT_CASES))
def test_wrong_draft_readback_stops_before_any_upload(tmp_path, capsys, case):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["release#1"] = DRAFT_CASES[case]
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_STOPPED and out["outcome"] == "stopped"
    assert out["stopped_phase"] == "draft_readback" and out["effects"]["release_id"] == 900001
    assert fake.labels()[-2:] == ["release", "revoke"]


@pytest.mark.parametrize("case, fault, code", [
    ("tag_exists", lambda f: f.tags.__setitem__(TAG, SOURCE), "tag_already_exists"),
    ("draft_exists", lambda f: f.releases.__setitem__(5, f._release(
        5, TAG, draft=True, body="x", name="x", target=SOURCE)), "release_already_exists"),
    ("case_variant_draft", lambda f: f.releases.__setitem__(5, f._release(
        5, "V0.7.8", draft=True, body="x", name="x", target=SOURCE)), "release_already_exists"),
    ("published_without_ref", lambda f: f.releases.__setitem__(5, f._release(
        5, TAG, draft=False, body="x", name="x", target=SOURCE)), "release_already_exists"),
    ("latest_moved", lambda f: setattr(f, "latest_id", None), "latest_release_mismatch"),
    ("source_unknown", lambda f: f.edit.__setitem__("commit", lambda p: {"sha": "f" * 40}),
     "source_commit_mismatch"),
    ("source_not_integrated", lambda f: f.edit.__setitem__("compare", lambda p: {
        **p, "status": "diverged", "behind_by": 2}), "source_not_integrated"),
])
def test_existing_target_or_wrong_source_refuses_before_any_write(tmp_path, capsys, case, fault,
                                                                  code):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fault(fake)
    exit_code, out = run(bundle, "publish", capsys, transport=fake)
    assert exit_code == pr.EXIT_STOPPED and out["error"]["code"] == code
    assert out["error"]["phase"] == "preconditions"
    assert "create" not in fake.labels() and fake.labels()[-1] == "revoke"


def _drop_asset(payload):
    return payload[:-1] if isinstance(payload, list) else {**payload,
                                                             "assets": payload["assets"][:-1]}


def _extra_asset(payload):
    extra = {"id": 1, "name": "extra.bin", "state": "uploaded", "size": 1,
             "content_type": "application/octet-stream",
             "uploader": {"login": BOT, "id": BOT_ID, "type": "Bot"}}
    if isinstance(payload, list):
        return payload + [extra]
    return {**payload, "assets": payload["assets"] + [extra]}


def _wrong_uploader(payload):
    payload[0]["uploader"] = {"login": "TobiasEdman", "id": 1, "type": "User"}
    return payload


@pytest.mark.parametrize("target, edit", [
    ("assets#1", _drop_asset), ("assets#1", _extra_asset), ("release#2", _drop_asset),
    ("release#2", _extra_asset), ("assets#1", _wrong_uploader),
])
def test_incomplete_or_foreign_inventory_refuses_publication(tmp_path, capsys, target, edit):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit[target] = edit
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_STOPPED and out["stopped_phase"] == "inventory"
    assert "publish" not in fake.labels()


def _add_rival(fake):
    fake.releases[6] = fake._release(6, TAG, draft=True, body="x", name="x", target=SOURCE)


def _change_draft(fake):
    fake.releases[900001]["body"] = "changed by someone else"


@pytest.mark.parametrize("race, code", [
    (lambda f: f.tags.__setitem__(TAG, "f" * 40), "tag_appeared_before_publication"),
    (_change_draft, "release_text_mismatch"),
    (_add_rival, "release_race_before_publication"),
    (lambda f: setattr(f, "latest_id", None), "latest_release_mismatch"),
])
def test_race_before_the_patch_refuses_publication(tmp_path, capsys, race, code):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.after["assets#1"] = race  # after the inventory, before the final re-read
    exit_code, out = run(bundle, "publish", capsys, transport=fake)
    assert exit_code == pr.EXIT_STOPPED
    assert out["error"] == {"code": code, "phase": "prepublish"}
    assert "publish" not in fake.labels()


@pytest.mark.parametrize("target, edit, code", [
    ("by_tag#2", lambda p: {**p, "id": 1}, "release_id_mismatch"),
    ("latest#3", lambda p: {**p, "id": LATEST_ID, "tag_name": LATEST_TAG},
     "latest_release_mismatch"),
    ("tag_ref#3", lambda p: {**p, "object": {"type": "tag", "sha": SOURCE}}, "tag_ref_mismatch"),
    ("assets#3", lambda p: [{**p[0], "digest": "sha256:" + "0" * 64}] + p[1:],
     "asset_digest_mismatch"),
])
def test_published_readback_mismatch_is_never_success(tmp_path, capsys, target, edit, code):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit[target] = edit
    exit_code, out = run(bundle, "publish", capsys, transport=fake)
    # Published, so never the exit code of a stop that left nothing published.
    assert exit_code == pr.EXIT_PUBLISHED_UNVERIFIED == 6
    assert out["outcome"] == "published_unverified"
    assert out["error"]["code"] == code and out["cleanup"]["token"] == "token_revoked"


@pytest.mark.parametrize("target, edit, code", [
    ("app", lambda p: {**p, "id": str(APP_ID)}, "app_identity_mismatch"),
    ("app", lambda p: {**p, "slug": "other-app"}, "app_identity_mismatch"),
    ("installation", lambda p: {**p, "app_id": True}, "installation_identity_mismatch"),
    ("installation", lambda p: {**p, "account": {"login": "someone"}},
     "installation_identity_mismatch"),
    ("installation", lambda p: {**p, "suspended_at": "2026-10-01T00:00:00Z"},
     "installation_identity_mismatch"),
])
def test_wrong_app_or_installation_stops_before_minting(tmp_path, capsys, target, edit, code):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit[target] = edit
    exit_code, out = run(bundle, "publish", capsys, transport=fake)
    assert exit_code == pr.EXIT_STOPPED and out["error"]["code"] == code
    assert "token" not in fake.labels() and out["cleanup"]["token"] == "no_token_minted"


@pytest.mark.parametrize("edit, code", [
    (lambda p: {**p, "permissions": {**p["permissions"], "workflows": "write"}},
     "token_permissions_mismatch"),
    (lambda p: {**p, "expires_at": iso(time.time() + 7200)}, "token_expiry_invalid"),
    (lambda p: {**p, "expires_at": "2026-10-23T12:00:00"}, "token_expiry_invalid"),
    (lambda p: {**p, "repositories": p["repositories"] * 2}, "token_repository_mismatch"),
    (lambda p: {**p, "repositories": [{**p["repositories"][0], "id": str(REPO_ID)}]},
     "token_repository_mismatch"),
    (lambda p: {**p, "repository_selection": "all"}, "token_repository_mismatch"),
])
def test_wrong_token_envelope_is_revoked_and_stops(tmp_path, capsys, edit, code):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["token"] = edit
    exit_code, out = run(bundle, "publish", capsys, transport=fake)
    assert exit_code == pr.EXIT_STOPPED and out["error"]["code"] == code
    assert fake.labels()[-2:] == ["token", "revoke"]
    assert out["cleanup"]["token"] == "token_revoked" and out["uncertain_phases"] == []


@pytest.mark.parametrize("target, edit, code", [
    ("repo", lambda p: {**p, "id": REPO_ID + 1}, "repository_identity_mismatch"),
    ("repo", lambda p: {**p, "node_id": "R_other"}, "repository_identity_mismatch"),
    ("list", lambda p: [{"id": True, "tag_name": "x"}], "release_list_malformed"),
])
def test_wrong_repository_reads_refuse(tmp_path, capsys, target, edit, code):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit[target] = edit
    exit_code, out = run(bundle, "publish", capsys, transport=fake)
    assert exit_code == pr.EXIT_STOPPED and out["error"]["code"] == code
    assert "create" not in fake.labels()


def test_release_pagination_is_bounded(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.padding = [{"id": 10 + i, "tag_name": "x%d" % i} for i in range(2000)]
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_STOPPED and out["error"]["code"] == "release_inventory_unbounded"
    assert fake.counts["list"] == pr.MAX_RELEASE_PAGES and "create" not in fake.labels()


# --------------------------------------------------------------------------
# Group 4: failure and durability.
# --------------------------------------------------------------------------

LOST = ["token", "create", "upload:" + WHEEL, "upload:SHA256SUMS", "publish"]


@pytest.mark.parametrize("label", LOST)
@pytest.mark.parametrize("when", ["after_effect", "before_effect"])
def test_lost_write_response_is_uncertain_and_never_retried(tmp_path, capsys, label, when):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    (fake.lose if when == "after_effect" else fake.lose_before).add(label)
    code, out = run(bundle, "publish", capsys, transport=fake)
    labels = fake.labels()
    assert code == pr.EXIT_UNCERTAIN and out["outcome"] == "uncertain"
    assert out["uncertain_phases"] == [phase_of(label)]
    assert fake.counts[label] == 1 and writes_after(labels, label) == []
    if label == "token":
        assert labels[-1] == "token"
        assert out["cleanup"]["token"] == "token_issuance_uncertain_expiry_limited"
    else:
        assert labels[-1] == "revoke" and out["cleanup"]["token"] == "token_revoked"
    assert receipt_of(bundle)["outcome"] == "uncertain"
    events = [(e["event"], e["phase"]) for e in journal_of(bundle)]
    assert ("intent", phase_of(label)) in events and ("confirmed", phase_of(label)) not in events
    assert ("uncertain", phase_of(label)) in events
    assert_no_secrets(bundle, out)


@pytest.mark.parametrize("target, phase", [
    ("app", "credential"), ("installation", "credential"), ("repo", "preconditions"),
    ("list", "preconditions"), ("release#1", "draft_readback"), ("assets#1", "inventory"),
    ("tag_ref#2", "prepublish"), ("release#4", "published_readback"),
])
def test_lost_read_stops_definitively_and_still_revokes(tmp_path, capsys, target, phase):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose_before.add(target)
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert out["uncertain_phases"] == [] and out["error"]["phase"] == phase
    assert out["error"]["code"] == "transport_failed"
    held = phase not in ("credential",)
    assert (fake.labels()[-1] == "revoke") is held
    published = phase == "published_readback"
    assert code == (pr.EXIT_PUBLISHED_UNVERIFIED if published else pr.EXIT_STOPPED)


def test_definitive_rejection_stops_without_retry(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.status["create"] = 422
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_STOPPED and out["outcome"] == "stopped"
    assert out["error"]["code"] == "write_rejected" and out["uncertain_phases"] == []
    assert fake.counts["create"] == 1 and fake.labels()[-1] == "revoke"


def test_server_error_on_upload_is_uncertain(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.status["upload:toolchain-lock.json"] = 502
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_UNCERTAIN
    assert out["uncertain_phases"] == ["upload:toolchain-lock.json"]
    assert "upload:SHA256SUMS" not in fake.labels() and fake.labels()[-1] == "revoke"


def test_wrong_upload_digest_is_uncertain_and_stops_uploading(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["upload:" + WHEEL] = lambda p: {**p, "digest": "sha256:" + "0" * 64}
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_UNCERTAIN and out["uncertain_phases"] == ["upload:" + WHEEL]
    assert fake.labels()[-2:] == ["upload:" + WHEEL, "revoke"]


@pytest.mark.parametrize("fault", ["publish_ok", "stopped"])
def test_revocation_failure_is_recorded_and_never_success(tmp_path, capsys, fault):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.status["revoke"] = 500
    if fault == "stopped":
        fake.status["create"] = 422
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_CLEANUP and out["cleanup"]["token"] == "revocation_failed"
    assert out["outcome"] == ("published_cleanup_uncertain" if fault == "publish_ok"
                              else "stopped")
    assert fake.counts["revoke"] == 1


@pytest.mark.parametrize("target, uncertain", [
    ("upload:toolchain-lock.json", ["upload:toolchain-lock.json"]), ("release#2", []),
    ("publish", ["publish"]),
])
def test_interruption_is_recorded_and_still_revokes(tmp_path, capsys, target, uncertain):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.interrupt.add(target)
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert out["error"]["code"] == "interrupted" and out["uncertain_phases"] == uncertain
    assert code == (pr.EXIT_UNCERTAIN if uncertain else pr.EXIT_STOPPED)
    assert fake.labels()[-1] == "revoke"


class RecordingFsync:
    """Real fsync, recording (inode, size); can fail once when a predicate holds.

    ``hooks`` are one-shot (predicate, action) pairs run before the sync; an
    action may send a signal or raise an interruption.
    """

    def __init__(self, bundle: Bundle) -> None:
        self.bundle = bundle
        self.synced: dict[int, int] = {}
        self.fail_when = None
        self.hooks: list = []

    def journal_last(self) -> dict | None:
        lines = (self.bundle.state / pr.JOURNAL).read_text().splitlines()
        return json.loads(lines[-1]) if lines else None

    def __call__(self, fd: int) -> None:
        info = os.fstat(fd)
        for hook in list(self.hooks):
            if hook[0](fd, info):
                self.hooks.remove(hook)
                hook[1]()
        if self.fail_when is not None and self.fail_when(fd, info):
            self.fail_when = None
            raise OSError("synthetic fsync failure")
        os.fsync(fd)
        self.synced[info.st_ino] = info.st_size


def _journal_fd_with_last(fsync: RecordingFsync, event: str, phase: str):
    def predicate(fd, info):
        journal = fsync.bundle.state / pr.JOURNAL
        if not journal.exists() or os.stat(journal).st_ino != info.st_ino:
            return False
        last = fsync.journal_last()
        return last is not None and (last["event"], last["phase"]) == (event, phase)
    return predicate


def test_every_write_follows_a_durable_intent(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fsync = RecordingFsync(bundle)
    observed = []

    def on_request(label: str) -> None:
        if label in WRITES[:3] or label.startswith("upload:"):
            journal = bundle.state / pr.JOURNAL
            info = os.stat(journal)
            last = fsync.journal_last()
            observed.append((label, (last["event"], last["phase"]),
                             fsync.synced.get(info.st_ino) == info.st_size))

    fake.on_request = on_request
    code, _ = run(bundle, "publish", capsys, transport=fake, fsync=fsync)
    assert code == pr.EXIT_OK
    assert observed == [(label, ("intent", phase_of(label)), True)
                        for label in ["token", "create", *UPLOADS, "publish"]]


def test_fsync_failure_before_the_effect_prevents_the_write(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fsync = RecordingFsync(bundle)
    fsync.fail_when = _journal_fd_with_last(fsync, "intent", "draft")
    code, out = run(bundle, "publish", capsys, transport=fake, fsync=fsync)
    assert code == pr.EXIT_STOPPED and out["error"]["code"] == "journal_write_failed"
    assert out["uncertain_phases"] == [] and "create" not in fake.labels()
    assert fake.labels()[-1] == "revoke"


def test_fsync_failure_after_the_effect_is_sticky_uncertainty(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fsync = RecordingFsync(bundle)
    fsync.fail_when = _journal_fd_with_last(fsync, "confirmed", "draft")
    code, out = run(bundle, "publish", capsys, transport=fake, fsync=fsync)
    # The receipt itself is written successfully, yet cannot erase the uncertainty.
    assert code == pr.EXIT_UNCERTAIN and out["receipt_persisted"] is True
    assert receipt_of(bundle)["uncertain_phases"] == ["draft"]
    assert fake.counts["create"] == 1 and not [x for x in fake.labels() if "upload" in x]


def test_receipt_persistence_failure_after_writes_is_uncertain(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fsync = RecordingFsync(bundle)
    receipt = bundle.state / pr.RECEIPT
    fsync.fail_when = lambda fd, info: receipt.exists() and os.stat(receipt).st_ino == info.st_ino
    code, out = run(bundle, "publish", capsys, transport=fake, fsync=fsync)
    assert code == pr.EXIT_UNCERTAIN and out["receipt_persisted"] is False
    assert out["outcome"] == "uncertain" and out["uncertain_phases"] == ["receipt_persistence"]
    assert fake.labels() == HAPPY  # published, but the record of it is not durable


def test_directory_fsync_failure_on_the_marker_stops_before_secrets(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fsync = RecordingFsync(bundle)
    fsync.fail_when = lambda fd, info: stat.S_ISDIR(info.st_mode)
    calls: list[str] = []
    code, out = run(bundle, "publish", capsys, transport=fake, fsync=fsync,
                    key_reader=lambda env: calls.append("secret"))
    assert code == pr.EXIT_REFUSED and out["error"] == "state_write_failed"
    assert calls == [] and fake.log == []


def test_second_invocation_after_the_start_marker_refuses(tmp_path, capsys):
    bundle = make_bundle(tmp_path)
    first = FakeGitHub()
    first.lose.add("create")
    assert run(bundle, "publish", capsys, transport=first)[0] == pr.EXIT_UNCERTAIN
    second, calls = FakeGitHub(), []
    code, out = run(bundle, "publish", capsys, transport=second,
                    key_reader=lambda env: calls.append("secret"))
    assert (code, out["error"]) == (pr.EXIT_REFUSED, "state_dir_not_empty")
    assert second.log == [] and calls == []


def _reconcile_only_reads(fake: FakeGitHub, start: int) -> None:
    for method, _url, _headers, _body, label in fake.log[start:]:
        assert method == "GET" or label in ("token", "revoke"), label


@pytest.mark.parametrize("lose, expected, code", [
    ("publish", "published_complete", pr.EXIT_OK),
    ("upload:SHA256SUMS", "draft_complete", pr.EXIT_STOPPED),
    ("upload:toolchain-lock.json", "draft_partial", pr.EXIT_STOPPED),
    ("token", "no_release", pr.EXIT_STOPPED),
])
def test_reconcile_is_read_only_and_names_the_proven_state(tmp_path, capsys, lose, expected,
                                                           code):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose.add(lose)
    assert run(bundle, "publish", capsys, transport=fake)[0] == pr.EXIT_UNCERTAIN
    fake.lose.clear()
    start = len(fake.log)
    exit_code, report = run(bundle, "reconcile", capsys, transport=fake)
    assert (exit_code, report["state"]) == (code, expected)
    assert report["cleanup"] == "token_revoked" and report["report_persisted"] is True
    assert report["journal"]["uncertain_phases"] == [phase_of(lose)]
    _reconcile_only_reads(fake, start)
    assert (bundle.state / "reconcile-001.json").exists()
    assert receipt_of(bundle)["outcome"] == "uncertain"  # reconcile never rewrites it
    assert_no_secrets(bundle, report)


def test_reconcile_reports_ambiguity_instead_of_repairing(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose.add("create")
    run(bundle, "publish", capsys, transport=fake)
    _add_rival(fake)
    start = len(fake.log)
    code, report = run(bundle, "reconcile", capsys, transport=fake)
    assert (code, report["state"]) == (pr.EXIT_UNCERTAIN, "ambiguous_multiple_releases")
    _reconcile_only_reads(fake, start)


def test_reconcile_requires_a_start_marker_and_its_client_cannot_write(tmp_path, capsys):
    bundle = make_bundle(tmp_path)
    code, out = run(bundle, "reconcile", capsys, transport=NoNetwork([]))
    assert (code, out["error"]) == (pr.EXIT_REFUSED, "publication_marker_missing")
    fake = FakeGitHub()
    client = pr.GitHubClient(pr.parse_plan(bundle.plan()), fake, readonly=True)
    client.bound_release_id = 900001
    spec = pr.parse_plan(bundle.plan()).assets[0]
    for attempt in (lambda: client.create_draft(TOKEN, "x"),
                    lambda: client.upload(TOKEN, spec, bundle.files[spec.name]),
                    lambda: client.publish(TOKEN, 900001)):
        with pytest.raises(pr.Refusal) as caught:
            attempt()
        assert caught.value.code == "readonly_write_refused"
    assert fake.log == []


# --------------------------------------------------------------------------
# Group 5: interruption at each phase, including inside cleanup. Real signals
# are sent to this process; sentinel handlers turn a stray one into a test
# failure instead of a dead pytest, and must be handed back after each run.
# --------------------------------------------------------------------------

SIGNALS = tuple(getattr(signal, name) for name in pr.INTERRUPT_SIGNALS)


class StraySignal(Exception):
    """The sentinel fired: the publisher had no handler for this signal."""


@contextlib.contextmanager
def sentinel_handlers():
    def sentinel(signum, _frame):
        raise StraySignal(signal.Signals(signum).name)

    previous = {number: signal.signal(number, sentinel) for number in SIGNALS}
    try:
        yield sentinel
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def send_signal(name: str) -> None:
    os.kill(os.getpid(), getattr(signal, name))


def signal_at(fake: FakeGitHub, plan: dict[str, str]) -> None:
    """Send signal ``plan[label]`` to this process as request ``label`` goes out."""
    def on_request(seen: str) -> None:
        for label in (seen, "%s#%d" % (seen, fake.counts[seen])):
            if label in plan:
                send_signal(plan.pop(label))
    fake.on_request = on_request


def run_contained(bundle: Bundle, mode: str, capsys, **kwargs) -> tuple[int, dict]:
    """Nothing may escape the run, and the previous handlers must be restored."""
    with sentinel_handlers() as sentinel:
        try:
            result = run(bundle, mode, capsys, **kwargs)
        except (KeyboardInterrupt, StraySignal) as exc:
            pytest.fail("escaped the run: %r" % exc)
        assert all(signal.getsignal(number) is sentinel for number in SIGNALS)
    return result


def _interrupt() -> None:
    raise KeyboardInterrupt


def _at_receipt(bundle: Bundle):
    receipt = bundle.state / pr.RECEIPT
    return lambda fd, info: receipt.exists() and os.stat(receipt).st_ino == info.st_ino


SIGNAL_CASES = {
    # case: (signal, request it arrives with, stopped phase, uncertain phases)
    "term_preconditions": ("SIGTERM", "repo", "preconditions", ()),
    "hup_upload": ("SIGHUP", "upload:toolchain-lock.json", "upload:toolchain-lock.json",
                   ("upload:toolchain-lock.json",)),
    "int_inventory": ("SIGINT", "release#2", "inventory", ()),
    "term_publish": ("SIGTERM", "publish", "publish", ("publish",)),
    "hup_published_readback": ("SIGHUP", "release#4", "published_readback", ()),
}


@pytest.mark.parametrize("case", sorted(SIGNAL_CASES))
def test_signal_interrupts_once_and_cleanup_still_revokes(tmp_path, capsys, case):
    name, label, phase, uncertain = SIGNAL_CASES[case]
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    signal_at(fake, {label: name})
    code, out = run_contained(bundle, "publish", capsys, transport=fake)
    assert out["error"] == {"code": "interrupted", "phase": phase, "signal": name}
    assert out["uncertain_phases"] == list(uncertain) and out["facts"]["signals"] == [name]
    published = phase == "published_readback"
    assert (code, out["outcome"]) == (
        (pr.EXIT_UNCERTAIN, "uncertain") if uncertain
        else (pr.EXIT_PUBLISHED_UNVERIFIED, "published_unverified") if published
        else (pr.EXIT_STOPPED, "stopped"))
    # Nothing follows the interrupted request but the one revocation.
    labels, base = fake.labels(), label.split("#")[0]
    nth = int(label.split("#")[1]) if "#" in label else 1
    interrupted = [index for index, seen in enumerate(labels) if seen == base][nth - 1]
    assert labels[interrupted + 1:] == ["revoke"]
    assert out["cleanup"]["token"] == "token_revoked"
    assert receipt_of(bundle) == {k: v for k, v in out.items() if k != "receipt_persisted"}
    events = [(e["event"], e["phase"]) for e in journal_of(bundle)]
    assert ("stopped", phase) in events and events[-1] == ("cleanup", "cleanup")


def test_signals_during_cleanup_are_deferred_and_recorded(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose_before.add("release#2")  # an ordinary stop, in the inventory
    fsync = RecordingFsync(bundle)
    fsync.hooks.append((_journal_fd_with_last(fsync, "stopped", "inventory"),
                        lambda: send_signal("SIGTERM")))
    signal_at(fake, {"revoke": "SIGINT"})
    code, out = run_contained(bundle, "publish", capsys, transport=fake, fsync=fsync)
    assert code == pr.EXIT_STOPPED and out["error"]["code"] == "transport_failed"
    assert out["facts"]["signals"] == ["SIGTERM", "SIGINT"]
    assert "cleanup_faults" not in out["facts"]
    assert out["cleanup"]["token"] == "token_revoked" and fake.counts["revoke"] == 1
    events = [(e["event"], e["phase"]) for e in journal_of(bundle)]
    assert events[-2:] == [("stopped", "inventory"), ("cleanup", "cleanup")]
    assert receipt_of(bundle)["outcome"] == "stopped"


def test_signal_during_setup_interrupts_before_any_secret_or_request(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fsync = RecordingFsync(bundle)
    marker = bundle.state / pr.MARKER
    fsync.hooks.append((lambda fd, info: marker.exists()
                        and os.stat(marker).st_ino == info.st_ino,
                        lambda: send_signal("SIGTERM")))
    calls: list[str] = []
    code, out = run_contained(bundle, "publish", capsys, transport=fake, fsync=fsync,
                              key_reader=lambda env: calls.append("secret"))
    assert code == pr.EXIT_STOPPED
    assert out["error"] == {"code": "interrupted", "phase": "start", "signal": "SIGTERM"}
    assert calls == [] and fake.log == []
    assert out["cleanup"]["token"] == "no_token_minted"
    assert receipt_of(bundle)["outcome"] == "stopped"


CLEANUP_INTERRUPTS = {
    # case: (fault, journal record whose fsync is interrupted, stage, exit, uncertain)
    "stop_record_after_read": (("lose_before", "release#2"), ("stopped", "inventory"),
                               "stop_record", pr.EXIT_STOPPED, []),
    "uncertain_record_after_lost_write": (("lose", "create"), ("uncertain", "draft"),
                                          "stop_record", pr.EXIT_UNCERTAIN, ["draft"]),
    "cleanup_record": (("lose_before", "release#2"), ("cleanup", "cleanup"), "revocation",
                       pr.EXIT_STOPPED, []),
}


@pytest.mark.parametrize("case", sorted(CLEANUP_INTERRUPTS))
def test_interruption_inside_cleanup_still_revokes_and_writes_the_receipt(tmp_path, capsys,
                                                                          case):
    (kind, label), (event, phase), stage, exit_code, uncertain = CLEANUP_INTERRUPTS[case]
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    getattr(fake, kind).add(label)
    fsync = RecordingFsync(bundle)
    fsync.hooks.append((_journal_fd_with_last(fsync, event, phase), _interrupt))
    code, out = run_contained(bundle, "publish", capsys, transport=fake, fsync=fsync)
    assert code == exit_code and out["uncertain_phases"] == uncertain
    assert out["facts"]["cleanup_faults"] == [{"stage": stage, "error": "interrupted"}]
    assert fake.counts["revoke"] == 1 and out["cleanup"]["token"] == "token_revoked"
    assert out["receipt_persisted"] is True
    assert receipt_of(bundle) == {k: v for k, v in out.items() if k != "receipt_persisted"}


def test_interrupted_revocation_is_recorded_as_failed(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose_before.add("release#2")
    fake.interrupt.add("revoke")
    code, out = run_contained(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_CLEANUP and out["cleanup"]["token"] == "revocation_failed"
    assert out["facts"]["revocation_error"] == "KeyboardInterrupt"
    assert fake.counts["revoke"] == 1 and receipt_of(bundle)["outcome"] == "stopped"


def test_interrupted_receipt_write_is_never_success(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fsync = RecordingFsync(bundle)
    fsync.hooks.append((_at_receipt(bundle), _interrupt))
    code, out = run_contained(bundle, "publish", capsys, transport=fake, fsync=fsync)
    assert code == pr.EXIT_UNCERTAIN and out["receipt_persisted"] is False
    assert out["outcome"] == "uncertain" and out["uncertain_phases"] == ["receipt_persistence"]
    assert fake.labels() == HAPPY and (bundle.state / pr.RECEIPT).exists()


def test_publish_refuses_before_the_marker_where_handlers_cannot_be_installed(tmp_path,
                                                                              capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    result: dict = {}
    worker = threading.Thread(  # signal handlers can only be set on the main thread
        target=lambda: result.update(out=run(bundle, "publish", capsys, transport=fake)))
    worker.start()
    worker.join(60)
    assert result["out"] == (pr.EXIT_REFUSED,
                             {"ready": False, "error": "signal_handlers_unavailable"})
    assert os.listdir(bundle.state) == [] and fake.log == []


@pytest.mark.parametrize("label, cleanup", [
    ("list", "token_revoked"), ("token", "token_issuance_uncertain_expiry_limited"),
])
def test_reconcile_interrupted_by_a_signal_cleans_up_and_reports(tmp_path, capsys, label,
                                                                 cleanup):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose.add("create")
    assert run(bundle, "publish", capsys, transport=fake)[0] == pr.EXIT_UNCERTAIN
    fake.lose.clear()
    fake.counts.clear()
    start = len(fake.log)
    signal_at(fake, {label: "SIGTERM"})
    code, report = run_contained(bundle, "reconcile", capsys, transport=fake)
    assert (code, report["state"], report["error"]) == (pr.EXIT_UNCERTAIN, "unreadable",
                                                        "interrupted")
    assert report["signals"] == ["SIGTERM"] and report["cleanup"] == cleanup
    assert report["report_persisted"] is True
    assert (fake.labels()[-1] == "revoke") is (cleanup == "token_revoked")
    _reconcile_only_reads(fake, start)


# --------------------------------------------------------------------------
# Exit codes, receipt provenance and the module's claims.
# --------------------------------------------------------------------------

def test_exit_codes_are_distinct_and_documented():
    codes = {"EXIT_OK": 0, "EXIT_REFUSED": 2, "EXIT_STOPPED": 3, "EXIT_UNCERTAIN": 4,
             "EXIT_CLEANUP": 5, "EXIT_PUBLISHED_UNVERIFIED": 6}
    assert {name: getattr(pr, name) for name in codes} == codes
    assert re.findall(r"^    (\d)  ", pr.__doc__, re.M) == ["0", "2", "3", "4", "5", "6"]
    # --reconcile mints and revokes a token and writes a local report.
    source = MODULE_PATH.read_text()
    assert "GET-only" not in source and "never writes" not in source


def test_published_unverified_outranks_a_failed_revocation(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["latest#3"] = lambda p: {**p, "id": LATEST_ID, "tag_name": LATEST_TAG}
    fake.status["revoke"] = 500
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert (code, out["outcome"]) == (pr.EXIT_PUBLISHED_UNVERIFIED, "published_unverified")
    assert out["cleanup"]["token"] == "revocation_failed"


def test_receipt_names_the_publisher_by_its_bytes_and_the_release_by_its_commit(tmp_path,
                                                                               capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    assert run(bundle, "publish", capsys, transport=fake)[0] == pr.EXIT_OK
    receipt = receipt_of(bundle)
    marker = json.loads((bundle.state / pr.MARKER).read_text())
    publisher = sha(Path(pr.__file__).read_bytes())
    for record in (receipt, marker):
        assert record["publisher_sha256"] == publisher == bundle.plan()["publisher"]["sha256"]
        assert record["target_commitish"] == SOURCE
    # Provenance is content-addressed: no checkout path is recorded.
    assert str(Path(pr.__file__).resolve().parent) not in json.dumps([receipt, marker])


# --------------------------------------------------------------------------
# Local checks before the start marker: key metadata (never content) and the
# TLS trust store. A failure refuses and leaves the state directory empty.
# --------------------------------------------------------------------------

def _key_files(tmp: Path) -> tuple[Path, Path]:
    keys = tmp / "keys"
    keys.mkdir(mode=0o700)
    key = keys / "app.pem"
    key.write_bytes(KEY)
    key.chmod(0o600)
    return keys, key


def _key_symlink(keys: Path, key: Path) -> dict:
    link = keys / "link.pem"
    link.symlink_to(key)
    return {pr.KEY_ENV: str(link)}


def _key_directory(keys: Path, key: Path) -> dict:
    key.unlink()
    key.mkdir(mode=0o700)
    return {pr.KEY_ENV: str(key)}


def _key_mutated(change):
    def apply(keys: Path, key: Path) -> dict:
        change(keys, key)
        return {pr.KEY_ENV: str(key)}
    return apply


KEY_CASES = {
    # Another owner needs root to set up; st_uid is checked with the mode bits.
    "unset": (lambda keys, key: {}, "private_key_path_unset"),
    "relative": (lambda keys, key: {pr.KEY_ENV: "keys/app.pem"},
                 "private_key_dir_path_not_canonical"),
    "missing": (_key_mutated(lambda keys, key: key.unlink()), "file_unreadable"),
    "symlink": (_key_symlink, "file_path_not_canonical"),
    "directory": (_key_directory, "special_file_refused"),
    "group_readable": (_key_mutated(lambda keys, key: key.chmod(0o640)),
                       "file_owner_mode_or_links_unsafe"),
    "hardlink": (_key_mutated(lambda keys, key: os.link(key, keys / "alias.pem")),
                 "file_owner_mode_or_links_unsafe"),
    "too_large": (_key_mutated(lambda keys, key: key.write_bytes(
        KEY + b"x" * pr.MAX_KEY_BYTES)), "file_too_large"),
    "directory_not_private": (_key_mutated(lambda keys, key: keys.chmod(0o750)),
                              "private_key_dir_unsafe"),
}
if os.getuid() != 0:  # root reads a write-only file
    KEY_CASES["unreadable"] = (_key_mutated(lambda keys, key: key.chmod(0o200)),
                               "file_unreadable")


@pytest.mark.parametrize("case", sorted(KEY_CASES))
def test_publish_checks_key_metadata_before_the_marker(tmp_path, capsys, case):
    bundle = make_bundle(tmp_path)
    setup, expected = KEY_CASES[case]
    env = setup(*_key_files(bundle.tmp))
    calls: list[str] = []
    capsys.readouterr()
    code = pr.main(["--plan", str(bundle.plan_path), "--publish"], transport=NoNetwork(calls),
                   key_reader=lambda env: calls.append("secret"), jwt_encoder=fake_encoder,
                   flags=FLAGS, env=env, tls_check=lambda: None)
    assert (code, json.loads(capsys.readouterr().out)) == (
        pr.EXIT_REFUSED, {"ready": False, "error": expected})
    assert calls == [] and os.listdir(bundle.state) == []


def test_key_check_reads_metadata_only(tmp_path, capsys):
    # Content is the key read's business, after the marker: a non-PEM file
    # with sound metadata passes the pre-marker check.
    bundle = make_bundle(tmp_path)
    _, key = _key_files(bundle.tmp)
    key.write_bytes(b"not a key")
    capsys.readouterr()
    code = pr.main(["--plan", str(bundle.plan_path), "--publish"], transport=NoNetwork([]),
                   jwt_encoder=fake_encoder, flags=FLAGS, env={pr.KEY_ENV: str(key)},
                   tls_check=lambda: None)
    out = json.loads(capsys.readouterr().out)
    assert code == pr.EXIT_STOPPED
    assert out["error"] == {"code": "private_key_not_pem", "phase": "credential"}


def _trust_store(monkeypatch, cafile: Path, capath: Path) -> None:
    monkeypatch.setattr(pr.ssl, "get_default_verify_paths", lambda: ssl.DefaultVerifyPaths(
        str(cafile), str(capath), "SSL_CERT_FILE", str(cafile), "SSL_CERT_DIR", str(capath)))


@pytest.mark.parametrize("case, expected", [
    ("absent", "tls_trust_store_unavailable"), ("garbage", "tls_trust_store_unloadable"),
])
def test_publish_checks_the_trust_store_before_the_marker(tmp_path, capsys, monkeypatch, case,
                                                          expected):
    bundle = make_bundle(tmp_path)
    _, key = _key_files(bundle.tmp)
    cafile = bundle.tmp / "ca.pem"
    if case == "garbage":
        cafile.write_text("not a certificate\n")
    _trust_store(monkeypatch, cafile, bundle.tmp / "no-ca-directory")
    calls: list[str] = []
    capsys.readouterr()
    code = pr.main(["--plan", str(bundle.plan_path), "--publish"], transport=NoNetwork(calls),
                   key_reader=lambda env: calls.append("secret"), jwt_encoder=fake_encoder,
                   flags=FLAGS, env={pr.KEY_ENV: str(key)})
    assert (code, json.loads(capsys.readouterr().out)) == (
        pr.EXIT_REFUSED, {"ready": False, "error": expected})
    assert calls == [] and os.listdir(bundle.state) == []


def test_publish_with_the_real_key_reader_and_trust_check(tmp_path, capsys, monkeypatch):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    _, key = _key_files(bundle.tmp)
    cafile = bundle.tmp / "ca.pem"
    cafile.write_text("synthetic")
    _trust_store(monkeypatch, cafile, bundle.tmp / "no-ca-directory")
    loaded = []
    monkeypatch.setattr(pr.ssl.SSLContext, "load_verify_locations",
                        lambda self, cafile=None, capath=None, cadata=None:
                        loaded.append((cafile, capath)))
    capsys.readouterr()
    code = pr.main(["--plan", str(bundle.plan_path), "--publish"], transport=fake,
                   jwt_encoder=fake_encoder, flags=FLAGS, env={pr.KEY_ENV: str(key)})
    assert code == pr.EXIT_OK and fake.labels() == HAPPY
    assert loaded == [(str(cafile), None)]


# --------------------------------------------------------------------------
# Group 6: mutant discrimination. Each test pins one safety property so that
# removing it changes the observable outcome; the mutation runner at the end
# of this file re-runs every named mutant against its focused tests.
# --------------------------------------------------------------------------

def test_upload_route_is_built_from_the_bound_id_not_the_reply(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["create"] = _bad_url
    fake.edit["release#1"] = _bad_url
    run(bundle, "publish", capsys, transport=fake)
    assert not [url for _m, url, *_ in fake.log if "someone/else" in url]
    assert not [x for x in fake.labels() if x.startswith("upload:")]


def test_post_is_sent_once_even_when_the_response_is_lost(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose.add("create")
    run(bundle, "publish", capsys, transport=fake)
    posts = [label for method, *_rest, label in fake.log if method == "POST"]
    assert posts == ["token", "create"]


def _replace_first_asset(edit):
    def apply(payload):
        items = payload if isinstance(payload, list) else payload["assets"]
        items[0] = edit(items[0])
        return payload
    return apply


@pytest.mark.parametrize("target", ["assets#1", "release#2"])
def test_inventory_binds_each_asset_to_the_id_its_upload_returned(tmp_path, capsys, target):
    # Same name, size, type, digest and uploader, but not the asset we uploaded.
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit[target] = _replace_first_asset(lambda item: {**item, "id": item["id"] + 1000})
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_STOPPED
    assert out["error"] == {"code": "asset_inventory_mismatch", "phase": "inventory",
                            "name": WHEEL}
    assert "publish" not in fake.labels()


def test_an_upload_reported_in_starter_state_is_not_confirmed(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["upload:" + WHEEL] = lambda p: {**p, "state": "starter"}
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_UNCERTAIN and out["uncertain_phases"] == ["upload:" + WHEEL]
    assert fake.labels()[-2:] == ["upload:" + WHEEL, "revoke"]


def test_a_starter_state_asset_in_the_inventory_refuses_publication(tmp_path, capsys):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.edit["assets#1"] = _replace_first_asset(lambda item: {**item, "state": "starter"})
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_STOPPED
    assert out["error"] == {"code": "asset_mismatch", "phase": "inventory", "name": WHEEL}
    assert "publish" not in fake.labels()


def test_reconcile_through_main_builds_a_client_that_refuses_writes(tmp_path, capsys,
                                                                    monkeypatch):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose.add("create")
    assert run(bundle, "publish", capsys, transport=fake)[0] == pr.EXIT_UNCERTAIN
    attempts: list[str] = []

    def probe(self) -> int:
        spec, data = self.p.assets[0]
        self.client.bound_release_id = 900001
        for attempt in (lambda: self.client.create_draft(TOKEN, "x"),
                        lambda: self.client.upload(TOKEN, spec, data),
                        lambda: self.client.publish(TOKEN, 900001)):
            try:
                attempt()
                attempts.append("sent")
            except pr.PublishError as exc:
                attempts.append(exc.code)
        return pr.EXIT_OK

    monkeypatch.setattr(pr.Reconciliation, "_run", probe)
    fake.lose.clear()
    start = len(fake.log)
    assert pr.main(["--plan", str(bundle.plan_path), "--reconcile"], transport=fake,
                   key_reader=lambda env: KEY, jwt_encoder=fake_encoder, flags=FLAGS,
                   env={}) == pr.EXIT_OK
    assert attempts == ["readonly_write_refused"] * 3 and len(fake.log) == start


class RecordingTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, method, url, headers, body, **kwargs):
        self.sent.append((method, url))
        return json_reply(201, {})


def test_upload_rehashes_the_bytes_immediately_before_sending(tmp_path):
    bundle, transport = make_bundle(tmp_path), RecordingTransport()
    plan = pr.parse_plan(bundle.plan())
    client = pr.GitHubClient(plan, transport)
    client.bind_release(900001)
    spec = plan.assets[0]
    data = bundle.files[spec.name]
    for changed in (bytes([data[0] ^ 1]) + data[1:], data + b"\x00", data[:-1]):
        with pytest.raises(pr.Refusal) as caught:
            client.upload(TOKEN, spec, changed)
        assert caught.value.code == "upload_bytes_changed"
    assert transport.sent == []


def test_a_write_is_never_sent_twice_by_the_client(tmp_path):
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose.add("create")
    client = pr.GitHubClient(pr.parse_plan(bundle.plan()), fake)
    outcomes = []
    for _ in range(2):
        try:
            client.create_draft(TOKEN, bundle.notes)
            outcomes.append("sent")
        except pr.PublishError as exc:
            outcomes.append(type(exc).__name__ + ":" + exc.code)
    assert outcomes == ["Uncertain:response_lost", "Refusal:write_replay_refused"]
    assert fake.counts["create"] == 1


# --------------------------------------------------------------------------
# Mutation runner. Each named mutant is applied to a temporary copy of the
# module and every focused test listed for it must then fail on an assertion
# or pytest.fail. Any other exception is a harness error: it fails the runner
# instead of counting as a kill. The control applies no mutation, and every
# focused test must pass on that unmodified copy. Re-run: pytest -k mutant.
# --------------------------------------------------------------------------

MUTANTS = {
    # name: (exact source text, replacement, focused tests as (name, params))
    "M04_inventory_ignores_upload_ids": (
        'name in confirmed and info["id"] == confirmed[name]["id"],', "name in confirmed,",
        (("test_inventory_binds_each_asset_to_the_id_its_upload_returned",
          {"target": "assets#1"}),
         ("test_inventory_binds_each_asset_to_the_id_its_upload_returned",
          {"target": "release#2"}))),
    "M07_asset_state_unchecked": (
        'and item.get("state") == "uploaded" and _int_eq(', "and _int_eq(",
        (("test_an_upload_reported_in_starter_state_is_not_confirmed", {}),
         ("test_a_starter_state_asset_in_the_inventory_refuses_publication", {}))),
    "M08_reconcile_client_writable": (
        'readonly=mode == "--reconcile")', "readonly=False)",
        (("test_reconcile_through_main_builds_a_client_that_refuses_writes", {}),)),
    "M22_upload_rehash_removed": (
        '_need(len(data) == spec.size and sha256_hex(data) == spec.sha256, '
        '"upload_bytes_changed")', "None",
        (("test_upload_rehashes_the_bytes_immediately_before_sending", {}),)),
    "release_author_unchecked": (
        'check_author(release.get("author"), plan, "release_author_mismatch")', "None",
        (("test_wrong_draft_from_create_is_uncertain_and_nothing_follows",
          {"case": "author_login"}),)),
    "release_source_unchecked": (
        '_need(release.get("target_commitish") == plan.target, "release_source_mismatch")',
        "None",
        (("test_wrong_draft_from_create_is_uncertain_and_nothing_follows",
          {"case": "source"}),)),
    "asset_digest_unchecked": (
        '_need(digest is None or digest == "sha256:" + spec.sha256,', "_need(True,",
        (("test_wrong_upload_digest_is_uncertain_and_stops_uploading", {}),)),
    "upload_url_unchecked": (
        '_need(release.get("upload_url") == upload_template(plan, rid), "upload_url_mismatch")',
        "None",
        (("test_wrong_draft_from_create_is_uncertain_and_nothing_follows",
          {"case": "upload_url_repository"}),)),
    "intent_fsync_skipped": (
        "self.fsync(self.fd)", "None",
        (("test_every_write_follows_a_durable_intent", {}),)),
    "write_replay_allowed": (
        "if (method, url) in self._writes:", "if False:",
        (("test_a_write_is_never_sent_twice_by_the_client", {}),)),
    "failed_revocation_counted_as_success": (
        '"published_verified" if self.cleanup == "token_revoked"',
        '"published_verified" if True',
        (("test_revocation_failure_is_recorded_and_never_success", {"fault": "publish_ok"}),)),
    "inflight_write_not_uncertain": (
        "self.uncertain.append(self.inflight)", "None",
        (("test_lost_write_response_is_uncertain_and_never_retried",
          {"label": "create", "when": "after_effect"}),)),
    "cleanup_stage_not_contained": (
        "except BaseException as exc:  # noqa: BLE001 - recorded in the receipt",
        "except PublishError as exc:  # mutant",
        (("test_interruption_inside_cleanup_still_revokes_and_writes_the_receipt",
          {"case": "stop_record_after_read"}),)),
    "receipt_write_not_contained": (
        "except BaseException:  # noqa: BLE001 - an unpersisted receipt is reported",
        "except PersistenceFailure:  # mutant",
        (("test_interrupted_receipt_write_is_never_success", {}),)),
    "signals_not_handled": (
        'INTERRUPT_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")', "INTERRUPT_SIGNALS = ()",
        (("test_signal_interrupts_once_and_cleanup_still_revokes",
          {"case": "term_preconditions"}),)),
    "signals_not_deferred": (
        "if self._armed and not self._fired:", "if not self._fired:",
        (("test_signal_during_setup_interrupts_before_any_secret_or_request", {}),
         ("test_signals_during_cleanup_are_deferred_and_recorded", {}))),
    "published_unverified_exits_as_stop": (
        "return EXIT_PUBLISHED_UNVERIFIED", "return EXIT_STOPPED",
        (("test_published_unverified_outranks_a_failed_revocation", {}),)),
    "key_metadata_unchecked": (
        "(key_check or check_private_key_file)(env)", "None",
        (("test_publish_checks_key_metadata_before_the_marker", {"case": "group_readable"}),)),
    "trust_store_unchecked": (
        "(tls_check or check_tls_trust)()", "None",
        (("test_publish_checks_the_trust_store_before_the_marker",
          {"case": "garbage", "expected": "tls_trust_store_unloadable"}),)),
}


def _load_copy(source: str, directory: Path, name: str):
    directory.mkdir()
    path = directory / "publish_release.py"
    path.write_text(source)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _run_focused(module, test_name: str, params: dict, workdir: Path, capsys) -> None:
    test = globals()[test_name]
    accepted = inspect.signature(test).parameters
    workdir.mkdir()
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setitem(globals(), "pr", module)  # every helper resolves pr late
        fixtures = {"tmp_path": workdir, "capsys": capsys, "monkeypatch": monkeypatch}
        test(**params, **{key: value for key, value in fixtures.items() if key in accepted})


@pytest.mark.parametrize("mutant", ["control", *sorted(MUTANTS)])
def test_mutant_is_killed_by_its_focused_tests(tmp_path, capsys, mutant):
    source = MODULE_PATH.read_text()
    base, name = tmp_path.resolve(), "publish_release_mutant_" + mutant
    try:
        if mutant == "control":
            module = _load_copy(source, base / "module", name)
            focused = dict.fromkeys((test, tuple(sorted(params.items())))
                                    for *_site, tests in MUTANTS.values()
                                    for test, params in tests)
            for index, (test, params) in enumerate(focused):
                _run_focused(module, test, dict(params), base / str(index), capsys)
            return
        original, replacement, tests = MUTANTS[mutant]
        assert source.count(original) == 1, "mutation site moved; update MUTANTS"
        module = _load_copy(source.replace(original, replacement), base / "module", name)
        for index, (test, params) in enumerate(tests):
            with pytest.raises((AssertionError, pytest.fail.Exception)):
                _run_focused(module, test, params, base / str(index), capsys)
    finally:
        sys.modules.pop(name, None)


def test_inflight_write_is_uncertain_even_if_the_stop_record_is_cut_short(
    tmp_path, capsys, monkeypatch
):
    # A lost draft-creation response leaves that write in flight. If the stop
    # record is interrupted before it promotes the write, the cleanup's own
    # promotion must still report it uncertain rather than as never sent.
    bundle, fake = make_bundle(tmp_path), FakeGitHub()
    fake.lose.add("create")

    def cut_short(self, exc):
        raise KeyboardInterrupt

    monkeypatch.setattr(pr.Publication, "_stopped", cut_short)
    code, out = run(bundle, "publish", capsys, transport=fake)
    assert code == pr.EXIT_UNCERTAIN and out["uncertain_phases"] == [phase_of("create")]
    assert out["cleanup"]["token"] == "token_revoked"
    assert fake.counts["create"] == 1
