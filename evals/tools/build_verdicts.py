#!/usr/bin/env python3
"""Rebuild ``evals/fixtures/verdicts.json`` from the GitHub durable record.

Reads every issue comment on ``TobiasEdman/multi-agentic`` (through ``gh api``
or a previously saved JSONL dump), keeps the ones whose body carries a
structured ``VERDICT PASS|BLOCK`` line, resolves the reviewed head/base SHAs,
the self-identified reviewer runtime and the PR author, and adds the diff stat
of head versus base (file count, additions, deletions; never diff bodies).

The fixture stores no comment bodies: only a sha256 of each body, so a row can
be re-verified against GitHub without copying review prose into the repo.

Usage::

    python evals/tools/build_verdicts.py --out evals/fixtures/verdicts.json \
        [--comments-jsonl saved_comments.jsonl] [--cache compare_cache.json]

``gh`` must be authenticated for the repository. The compare cache lets a
rebuild skip ``compare`` calls that already succeeded.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPO = "TobiasEdman/multi-agentic"

VERDICT_RE = re.compile(
    r"^\W{0,6}(canonical\s+|review\s+|final\s+)?verdict\W{0,6}\s*\**\s*"
    r"(PASS|BLOCK|NEEDS[_ ]CHANGES|FAIL)\b",
    re.I | re.M,
)
HEAD_PATTERNS = [
    ("structured", re.compile(r"\bhead=([0-9a-f]{40})\b")),
    ("prose", re.compile(r"(?:reviewed head|exact head|exact sha|head sha|head)\W{0,12}`?([0-9a-f]{40})`?", re.I)),
    ("prose", re.compile(r"\bbound to\W{0,4}`?([0-9a-f]{40})`?", re.I)),
    ("prose", re.compile(r"\breview of\W{0,4}`?([0-9a-f]{40})`?", re.I)),
]
BASE_PATTERNS = [
    ("structured", re.compile(r"\bbase=([0-9a-f]{40})\b")),
    ("prose", re.compile(r"(?:reviewed base|exact base|base sha|live base|base)\W{0,12}(?:main\s*@\s*)?`?([0-9a-f]{40})`?", re.I)),
]
REVIEWER_PATTERNS = [
    ("structured", re.compile(r"\breviewer=(claude|codex|mistral)\b", re.I)),
    ("tag", re.compile(r"^\s*\[(claude|codex)\b", re.I | re.M)),
    ("prose", re.compile(r"reviewer(?: runtime)?\W{0,8}\**\s*\**\s*(claude|codex)", re.I)),
    ("prose", re.compile(r"independent (claude|codex) (?:\w+ )?review", re.I)),
    ("prose", re.compile(r"(claude|codex)[^\n]{0,40}\breviewer\b", re.I)),
]
AUTHOR_RUNTIME_RE = re.compile(r"\bauthor=(claude|codex|mistral|human)\b", re.I)


def gh_json(path: str, paginate: bool = False) -> list | dict:
    cmd = ["gh", "api"] + (["--paginate", "--slurp"] if paginate else []) + [path]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    data = json.loads(out)
    if paginate:
        merged: list = []
        for page in data:
            merged.extend(page)
        return merged
    return data


def load_comments(jsonl: Path | None) -> list[dict]:
    if jsonl is not None:
        rows = [json.loads(line) for line in jsonl.read_text().splitlines() if line.strip()]
        return [
            {
                "at": r["at"],
                "pr": int(r["pr"]),
                "user": r["user"],
                "body": r.get("body") or "",
            }
            for r in rows
        ]
    raw = gh_json(
        f"repos/{REPO}/issues/comments?per_page=100&sort=created&direction=asc",
        paginate=True,
    )
    rows = []
    for c in raw:
        issue_url = c.get("issue_url") or ""
        rows.append(
            {
                "at": c["created_at"],
                "pr": int(issue_url.rsplit("/", 1)[-1]),
                "user": (c.get("user") or {}).get("login", ""),
                "body": c.get("body") or "",
            }
        )
    return rows


def first_match(patterns, text: str) -> tuple[str | None, str | None]:
    for source, pattern in patterns:
        m = pattern.search(text)
        if m:
            return m.group(1).lower(), source
    return None, None


def load_pulls() -> dict[int, dict]:
    raw = gh_json(f"repos/{REPO}/pulls?state=all&per_page=100", paginate=True)
    out = {}
    for p in raw:
        out[int(p["number"])] = {
            "author": (p.get("user") or {}).get("login", ""),
            "head_ref": (p.get("head") or {}).get("ref"),
            "base_ref": (p.get("base") or {}).get("ref"),
            "state": p.get("state"),
            "merged_at": p.get("merged_at"),
        }
    return out


def compare(base: str, head: str, cache: dict) -> dict | None:
    key = f"{base}...{head}"
    if key in cache:
        return cache[key]
    try:
        data = gh_json(f"repos/{REPO}/compare/{key}?per_page=1")
    except subprocess.CalledProcessError as exc:
        sys.stderr.write(f"compare {key[:7]}..{key[-7:]} failed: {exc.stderr.strip()[:120]}\n")
        cache[key] = None
        return None
    files = data.get("files") or []
    stat = {
        "files": len(files),
        "additions": sum(f.get("additions", 0) for f in files),
        "deletions": sum(f.get("deletions", 0) for f in files),
        "commits": data.get("total_commits"),
        "status": data.get("status"),
    }
    # The compare endpoint pages files at 300 per call; flag the rare large diff.
    if len(files) >= 300:
        stat["truncated_files"] = True
    cache[key] = stat
    return stat


def render(out: dict) -> str:
    """One compact JSON object per verdict row, so diffs stay line-oriented."""
    head = {k: v for k, v in out.items() if k not in ("verdicts", "block_then_pass")}
    lines = [json.dumps(head, indent=1)[:-2]]  # drop closing "\n}"
    for key in ("verdicts", "block_then_pass"):
        lines.append(f',\n "{key}": [\n')
        lines.append(",\n".join("  " + json.dumps(row, separators=(",", ":")) for row in out[key]))
        lines.append("\n ]")
    lines.append("\n}\n")
    return "".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--comments-jsonl", type=Path, default=None)
    ap.add_argument("--cache", type=Path, default=None)
    ap.add_argument("--no-compare", action="store_true", help="skip diff stats")
    args = ap.parse_args()

    cache: dict = {}
    if args.cache and args.cache.exists():
        cache = json.loads(args.cache.read_text())

    comments = load_comments(args.comments_jsonl)
    pulls = load_pulls()

    verdicts = []
    for c in comments:
        m = VERDICT_RE.search(c["body"])
        if not m:
            continue
        body = c["body"]
        verdict = m.group(2).upper().replace(" ", "_")
        head, head_src = first_match(HEAD_PATTERNS, body)
        base, base_src = first_match(BASE_PATTERNS, body)
        reviewer, reviewer_src = first_match(REVIEWER_PATTERNS, body)
        author_rt = AUTHOR_RUNTIME_RE.search(body)
        pr = pulls.get(c["pr"], {})
        row = {
            "pr": c["pr"],
            "at": c["at"],
            "verdict": verdict,
            "head": head,
            "base": base,
            "reviewer_runtime": reviewer or "unknown",
            "author_runtime": author_rt.group(1).lower() if author_rt else None,
            "posted_by": c["user"],
            "pr_author": pr.get("author"),
            "head_ref": pr.get("head_ref"),
            "base_ref": pr.get("base_ref"),
            "parse": {
                "head": head_src or "missing",
                "base": base_src or "missing",
                "reviewer": reviewer_src or "missing",
            },
            "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "diff_stat": None,
        }
        if head and base and not args.no_compare:
            row["diff_stat"] = compare(base, head, cache)
        verdicts.append(row)

    verdicts.sort(key=lambda r: (r["pr"], r["at"]))

    # BLOCK -> PASS pairs: for every BLOCK, the first later PASS on the same PR.
    by_pr: dict[int, list[dict]] = defaultdict(list)
    for v in verdicts:
        by_pr[v["pr"]].append(v)
    pairs = []
    for pr_number, rows in sorted(by_pr.items()):
        pending_block = None
        for v in rows:
            if v["verdict"] == "BLOCK" and pending_block is None:
                pending_block = v
            elif v["verdict"] == "PASS" and pending_block is not None:
                pairs.append(
                    {
                        "pr": pr_number,
                        "block": {"at": pending_block["at"], "head": pending_block["head"]},
                        "pass": {"at": v["at"], "head": v["head"]},
                        "head_changed": (
                            None
                            if not (pending_block["head"] and v["head"])
                            else pending_block["head"] != v["head"]
                        ),
                    }
                )
                pending_block = None

    counts = {"PASS": 0, "BLOCK": 0, "NEEDS_CHANGES": 0, "FAIL": 0}
    for v in verdicts:
        counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
    out = {
        "schema_version": 1,
        "source": {
            "repository": REPO,
            "comments_endpoint": "repos/{repo}/issues/comments?per_page=100&sort=created&direction=asc",
            "verdict_regex": VERDICT_RE.pattern,
            "note": "Bodies are not stored; body_sha256 is sha256 of the UTF-8 comment body.",
        },
        "summary": {
            "verdicts": counts,
            "prs_with_verdict": len(by_pr),
            "prs_block_then_pass": len({p["pr"] for p in pairs}),
            "block_then_pass_pairs": len(pairs),
        },
        "verdicts": verdicts,
        "block_then_pass": pairs,
    }
    args.out.write_text(render(out), encoding="utf-8")
    if args.cache:
        args.cache.write_text(json.dumps(cache, indent=0, sort_keys=True))
    print(json.dumps(out["summary"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
