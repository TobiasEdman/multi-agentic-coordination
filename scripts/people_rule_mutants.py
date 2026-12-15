#!/usr/bin/env python3
"""Mutants of the people rule (human collaboration phase 1).

Each mutant patches one guard in a scratch copy of the repository, runs the
people tests against the copy, and records whether a test failed (killed)
or every test still passed (survived). The working tree is never modified:
the copy is discarded after each run, which is the restore.

usage: PYTHONPATH=.:src python scripts/people_rule_mutants.py [--json]
A no-op baseline runs first in the same environment and must be green;
otherwise nothing counts and the script exits 2.

Exit status: 0 when every mutant is killed, 1 when one survives, 2 when the
baseline is red, a mutant no longer applies (the code it patches has
changed) or a mutant run errors before any test fails.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    "tests/test_people.py",
    "tests/test_people_rule.py",
    "tests/test_people_landing.py",
    "tests/test_people_review_findings.py",
)
CP = "src/agentic_task/comms_protocol.py"

# (name, file, original text, mutated text)
MUTANTS = (
    (
        "drop-other-person-check",
        CP,
        "        and approver.casefold() != director.casefold()\n",
        "",
    ),
    (
        "other-person-compared-with-case",
        CP,
        "        and approver.casefold() != director.casefold()\n",
        "        and approver != director\n",
    ),
    (
        "agent-pass-lands-with-two-people",
        CP,
        "        human_approval\n        and isinstance(landing, dict)",
        "        isinstance(landing, dict)",
    ),
    (
        "two-people-read-as-one",
        CP,
        "        return self.people <= 1\n",
        "        return self.people <= 2\n",
    ),
    (
        "roster-change-ignored",
        CP,
        '    if people.get("unchanged") is not True:\n        failures.append("roster-changed")\n',
        '    if False:\n        failures.append("roster-changed")\n',
    ),
    (
        "roster-read-from-head-not-base",
        "src/agentic_task/people.py",
        "    raw = reader(repo_root, base_sha, ROSTER_PATH)\n",
        '    raw = reader(repo_root, "HEAD", ROSTER_PATH)\n',
    ),
    (
        "vendors-counted-from-head-not-base",
        "src/agentic_task/people.py",
        "    declaration = load_declaration(repo_root, base_sha, reader=reader)\n",
        '    declaration = load_declaration(repo_root, "HEAD", reader=reader)\n',
    ),
    (
        "unavailable-vendor-counted",
        "src/agentic_task/review_dispatch.py",
        '            if not isinstance(config, Mapping) or config.get("available", True) is False:\n'
        "                continue\n            vendor",
        "            if not isinstance(config, Mapping):\n                continue\n            vendor",
    ),
    (
        "confirmation-after-approval-binds",
        CP,
        '        if parse_ts(comment.get("created_at")) >= review_started:\n            continue\n',
        "",
    ),
    (
        "two-confirmers-pick-one",
        CP,
        "    if len(confirmed) != 1:\n",
        "    if not confirmed:\n",
    ),
    (
        "trailer-attribution-ignored",
        CP,
        '                return False, "a Requested-by trailer names someone other than the directing person"\n',
        "                pass\n",
    ),
    (
        "approval-on-another-head",
        CP,
        '    _require(review.get("commit_id") == verdict["head_sha"],\n'
        '             "the approval review is not on the reviewed head")\n',
        "",
    ),
    (
        "base-roster-objectors-dropped",
        CP,
        "| set(TRUSTED_PRINCIPALS) | set(extra_objectors)",
        "| set(TRUSTED_PRINCIPALS)",
    ),
    (
        "engine-people-rule-dropped",
        "src/agentic_task/approval.py",
        "    if not _people_independent(a, b, people_rule, people_of or {}):\n        return False\n",
        "",
    ),
    (
        'confirmation-not-bound-to-head',
        'src/agentic_task/comms_protocol.py',
        '        if line_head != head_sha:\n            continue  # it vouches for another head: not this one\n',
        '',
    ),
    (
        'confirmation-only-before-approval',
        'src/agentic_task/comms_protocol.py',
        '        _review_started(verdict, people, all_reviews, comments, parse_ts(review.get("submitted_at"))),',
        '        parse_ts(review.get("submitted_at")),',
    ),
    (
        'p-from-the-reviewed-base-only',
        'src/agentic_task/comms_protocol.py',
        '        "size": max(reviewed_size, live_size),\n',
        '        "size": reviewed_size,\n',
    ),
    (
        'review-objections-ignored',
        'src/agentic_task/comms_protocol.py',
        '    elif people.get("objections") != []:\n        failures.append("review-objection")\n',
        '    elif False:\n        failures.append("review-objection")\n',
    ),
    (
        'review-block-bodies-unscanned',
        'src/agentic_task/comms_protocol.py',
        '        _refuse_hidden_block(body, [], block)\n        state = review.get("state")\n',
        '        state = review.get("state")\n',
    ),
    (
        'changes-requested-not-an-objection',
        'src/agentic_task/comms_protocol.py',
        '        if review.get("state") == "CHANGES_REQUESTED":\n            objections.append',
        '        if False:\n            objections.append',
    ),
    (
        'approver-latest-not-required',
        'src/agentic_task/comms_protocol.py',
        '        elif login == approver and review_id != approval_id:\n',
        '        elif False:\n',
    ),
    (
        'human-gate-owned-by-the-label',
        'src/agentic_task/comms_protocol.py',
        '            owner = f"human:{author.casefold()}" if runtime == "human" else runtime\n',
        '            owner = runtime\n',
    ),
    (
        'owner-gate-holds-dropped-by-roster',
        'src/agentic_task/comms_protocol.py',
        '            principal_logins.append(Logins(dict.fromkeys(found + TRUSTED_PRINCIPALS)))\n',
        '            principal_logins.append(Logins(dict.fromkeys(found)))\n',
    ),
    (
        'review-carrier-id-compared-with-comment-ids',
        'src/agentic_task/comms_protocol.py',
        '        0 if _review_ref(repo, number, verdict["durable_ref"]) is not None\n        else int(',
        '        int(',
    ),
    (
        'snapshot-objectors-without-the-roster',
        'src/agentic_task/comms_protocol.py',
        '        "objectors": list(dict.fromkeys(trusted_principals(roster) + trusted_principals(live))),',
        '        "objectors": list(TRUSTED_PRINCIPALS),',
    ),
    (
        'history-scan-objectors-without-the-roster',
        'src/agentic_task/comms_protocol.py',
        '            tuple(jit.get("people", {}).get("objectors", ())),',
        '            (),',
    ),
    (
        't2-relief-ignores-the-tier',
        'src/agentic_task/comms_protocol.py',
        '    return not (rule.tier == 2 and docs_only is True)\n',
        '    return not (docs_only is True)\n',
    ),
    (
        't2-relief-on-the-human-route',
        'src/agentic_task/comms_protocol.py',
        '    if not human_approval and not landing_needs_other_person(',
        '    if not landing_needs_other_person(',
    ),
    (
        'documentation-exclusions-dropped',
        'src/agentic_task/comms_protocol.py',
        '    if any(directory in _NOT_DOCUMENTATION_DIRS for directory in directories) or any(\n',
        '    if False or any(\n',
    ),
    (
        'tier-read-from-the-head',
        'src/agentic_task/comms_protocol.py',
        '            for sha in dict.fromkeys((verdict["base_sha"], base_object["sha"]))\n',
        '            for sha in (verdict["head_sha"],)\n',
    ),
    (
        'tier-lowest-of-the-bases',
        'src/agentic_task/comms_protocol.py',
        '        people["tier"] = next(iter(tiers)) if len(tiers) == 1 else 3\n',
        '        people["tier"] = min(tiers)\n',
    ),
    (
        'probe-counts-an-unavailable-vendor',
        'src/agentic_task/review_dispatch.py',
        '        if config.get("available", True) is False:\n            seen[name] = "declared-unavailable"\n            continue\n',
        '',
    ),
    (
        'probe-ignores-the-path',
        'src/agentic_task/review_dispatch.py',
        '        if which(command, path=path) is None:\n',
        '        if False:\n',
    ),
    (
        'v-from-the-static-declaration',
        'src/agentic_task/people.py',
        '    return vendor_probe(declaration, path=path, which=which)["V"]',
        '    return 0 if declaration is None else len(declaration.available_vendors())',
    ),
    (
        'plain-gate-reads-the-default-branch',
        'src/agentic_task/comms_protocol.py',
        '                     or reader is not None else principals_for(repo, pull=number))',
        '                     or reader is not None else principals_for(repo))',
    ),
    (
        'unscoped-grant-trusts-the-evidence-repository',
        'src/agentic_task/comms_protocol.py',
        '    else:\n        principals = Logins(TRUSTED_PRINCIPALS)\n',
        '    else:\n        principals = principals_for(match.group(1))\n',
    ),
    (
        'trailer-matched-by-one-spelling',
        'src/agentic_task/comms_protocol.py',
        'r"^\\W*requested[\\W_]{0,3}by\\s*:(.*)$"',
        'r"^[ \\t]*requested-by[ \\t]*:(.*)$"',
    ),
    (
        'principal-without-a-person-becomes-one',
        'src/agentic_task/approval.py',
        '            if isinstance(value, str) and value.strip()\n',
        '',
    ),
    (
        'duplicate-tree-entry-accepted',
        'src/agentic_task/comms_protocol.py',
        '    _require(len(matches) <= 1, f"base tree lists {name!r} more than once")\n',
        '',
    ),
    (
        'directory-mode-unchecked',
        'src/agentic_task/comms_protocol.py',
        '        _require(entry.get("type") == "tree" and entry.get("mode") == "040000",',
        '        _require(entry.get("type") == "tree",',
    ),
    (
        'approver-dismissed-review-ignored',
        'src/agentic_task/comms_protocol.py',
        '            state == "DISMISSED" and approver is not None and login.casefold() == approver\n',
        '            False\n',
    ),
    (
        'objections-only-on-the-head',
        'src/agentic_task/comms_protocol.py',
        '        state = review.get("state")\n        if state in ("APPROVED", "CHANGES_REQUESTED") or (',
        '        if review.get("commit_id") != verdict["head_sha"]:\n            continue\n        state = review.get("state")\n        if state in ("APPROVED", "CHANGES_REQUESTED") or (',
    ),
    (
        'persons-blocks-only-after-the-carrier',
        'src/agentic_task/comms_protocol.py',
        '    if people["size"] >= 2:\n        # With two or more people a person\'s BLOCK refuses whenever it was\n',
        "    if False:\n        # With two or more people a person's BLOCK refuses whenever it was\n",
    ),
    (
        'documentation-admits-dot-directories',
        'src/agentic_task/comms_protocol.py',
        '    if any(part.startswith(".") for part in parts):\n        return False\n',
        '',
    ),
    (
        'documentation-admits-any-file-under-docs',
        'src/agentic_task/comms_protocol.py',
        '    return folded.startswith("docs/") and name.endswith(_DOCS_ONLY_SUFFIXES)',
        '    return folded.startswith("docs/")',
    ),
    (
        'documentation-admits-instruction-files',
        'src/agentic_task/comms_protocol.py',
        '    if name in _INSTRUCTION_OR_OWNERSHIP_FILES or name.endswith(_INSTRUCTION_SUFFIXES):\n',
        '    if False:\n',
    ),
    (
        'tier-highest-of-the-bases',
        'src/agentic_task/comms_protocol.py',
        '        people["tier"] = next(iter(tiers)) if len(tiers) == 1 else 3\n',
        '        people["tier"] = max(tiers)\n',
    ),
    (
        'logins-compared-with-case',
        'src/agentic_task/comms_protocol.py',
        '        return any(isinstance(known, str) and known.casefold() == key for known in self)\n',
        '        return any(known == login for known in self)\n',
    ),
    (
        'documentation-from-the-live-file-list',
        'src/agentic_task/comms_protocol.py',
        '        comparison = _gh_json(\n            ["api", f"repos/{repo}/compare/{verdict[\'base_sha\']}...{verdict[\'head_sha\']}"]\n        )\n',
        '        comparison = {"files": _gh_json_all(f"repos/{repo}/pulls/{number}/files")}\n',
    ),
    (
        'pending-review-starts-review',
        'src/agentic_task/comms_protocol.py',
        '        if review.get("state") == "PENDING":\n            # GitHub lists',
        '        if False:\n            # GitHub lists',
    ),
    (
        'documentation-admits-txt-under-docs',
        'src/agentic_task/comms_protocol.py',
        '_DOCS_ONLY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")',
        '_DOCS_ONLY_SUFFIXES = (".txt", ".png", ".jpg", ".jpeg", ".gif", ".webp")',
    ),
    (
        'person-comment-block-binds-the-base-again',
        'src/agentic_task/comms_protocol.py',
        '        for comment in theirs:\n            _refuse_person_block_on_head(str(comment.get("body") or ""), verdict)\n',
        '',
    ),
    (
        'review-body-block-on-head-unscanned',
        'src/agentic_task/comms_protocol.py',
        '        _refuse_person_block_on_head(body, verdict)\n',
        '',
    ),
    (
        'person-block-matches-any-head',
        'src/agentic_task/comms_protocol.py',
        '                not (line[0] == "BLOCK" and line[1] in work_object and line[2] in head),',
        '                not (line[0] == "BLOCK" and line[1] in work_object),',
    ),
    (
        'from-first-comment-scan-without-the-owner',
        'src/agentic_task/comms_protocol.py',
        '        persons = {login.casefold() for login in (*people["objectors"], *TRUSTED_PRINCIPALS)}\n',
        '        persons = {login.casefold() for login in people["objectors"]}\n',
    ),
    (
        'documentation-excluded-dirs-only-at-the-root',
        'src/agentic_task/comms_protocol.py',
        '    if any(directory in _NOT_DOCUMENTATION_DIRS for directory in directories) or any(\n',
        '    if any(directory in _NOT_DOCUMENTATION_DIRS for directory in directories[:1]) or any(\n',
    ),
    (
        'other-runtimes-instruction-names-admitted',
        'src/agentic_task/comms_protocol.py',
        '"gemini.md", "mistral.md", "qwen.md", "warp.md", "crush.md", "conventions.md", "jules.md",',
        '"gemini.md", "mistral.md",',
    ),
    (
        'dismissed-approver-compared-with-case',
        'src/agentic_task/comms_protocol.py',
        '            state == "DISMISSED" and approver is not None and login.casefold() == approver\n',
        '            state == "DISMISSED" and approver is not None and login == approver\n',
    ),
    (
        'persons-scan-case-sensitive',
        'src/agentic_task/comms_protocol.py',
        '            and comment["user"]["login"].casefold() in persons\n',
        '            and comment["user"]["login"] in persons\n',
    ),
)


def run_baseline() -> dict:
    """The unmutated copy, in the same environment as every mutant. Kills
    count only when this is green: a red baseline would make every mutant
    look killed."""
    return run_mutant("baseline (no mutation)", "", "", "")


def run_mutant(name: str, rel: str, old: str, new: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="people-mutant-") as scratch:
        copy = Path(scratch) / "tree"
        shutil.copytree(
            ROOT, copy, ignore=shutil.ignore_patterns(".venv", ".git", "__pycache__", ".pytest_cache"),
        )
        if rel:
            target = copy / rel
            text = target.read_text(encoding="utf-8")
            if text.count(old) != 1:
                return {"mutant": name, "file": rel, "result": "not-applied",
                        "detail": f"pattern found {text.count(old)} times"}
            target.write_text(text.replace(old, new), encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *TESTS],
            cwd=copy, capture_output=True, text=True,
            env={"PYTHONPATH": f"{copy}:{copy}/src", "PATH": "/usr/bin:/bin:/usr/local/bin",
                 "HOME": scratch},
        )
        lines = completed.stdout.strip().splitlines()
        failed = [line for line in lines if line.startswith("FAILED ")]
        # Only a failing test is a kill; a run that errors before any test
        # fails (a mutant that no longer compiles) proves nothing.
        result = "killed" if failed else ("survived" if completed.returncode == 0 else "error")
        return {
            "mutant": name,
            "file": rel,
            "result": result,
            "detail": (failed[0].removeprefix("FAILED ") if failed else (lines[-1] if lines else "")),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    baseline = run_baseline()
    if baseline["result"] != "survived":
        # "survived" for the unmutated copy means every test passed.
        print(f"baseline is not green ({baseline['result']}): {baseline['detail']}")
        print("no mutant result counts against a red baseline")
        return 2
    if not args.json:
        print(f"{'green':<12} {baseline['mutant']:<38} {baseline['detail']}")
    results = [run_mutant(*mutant) for mutant in MUTANTS]
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for result in results:
            print(f"{result['result']:<12} {result['mutant']:<38} {result['detail']}")
        killed = sum(result["result"] == "killed" for result in results)
        print(f"{killed} killed, {len(results) - killed} not killed, of {len(results)}")
    if any(result["result"] in ("not-applied", "error") for result in results):
        return 2
    return 0 if all(result["result"] == "killed" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
