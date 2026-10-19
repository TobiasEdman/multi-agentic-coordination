#!/usr/bin/env python3
"""Measure the correction judge's current prompt against one half of the hand labels.

Prompt work on ``mine_corrections.JUDGE_PROMPT`` is done against the dev half
only; the held-out half is scored once, for the prompt that is kept.

    tune_judge.py split                                     # (re)write fixtures/corrections-judge-split.json
    tune_judge.py eval --half dev --runs 3                  # judge the dev rows 3x with the current prompt
    tune_judge.py eval --half heldout --confirm-final       # once, at the end

A held-out run refuses to start without ``--confirm-final``, and every
held-out run is appended to ``heldout-evaluations.jsonl`` in the evidence
directory (prompt sha, model, timestamp, score), so "scored once" can be
checked afterwards instead of taken on trust. Earlier held-out runs of the
same prompt are printed before a new one starts.

``eval`` reuses ``mine_corrections.judge_batch``, so every call has the same
isolation as the audit itself (no tools, no settings, empty temp cwd, no
session persistence). Its rows go to ``--out-dir`` (a scratch directory by
default), never to the audit's ``judged.jsonl``, so tuning runs cannot be
cached into, or mixed with, the audit's judgements.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mine_corrections as mc  # noqa: E402


def write_split(fixture_path: Path, split_path: Path) -> dict[str, list[str]]:
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    split = mc.split_fixture(fixture["events"])
    data = {
        "schema_version": 1,
        "fixture": fixture_path.name,
        "method": f"stratified by label; within a label ids ordered by sha256('{mc.SPLIT_SALT}:<id>'), alternating dev, heldout "
                  "(mine_corrections.split_fixture). Prompt work uses dev only; heldout is scored once for the kept prompt.",
        "salt": mc.SPLIT_SALT,
        "dev": sorted(i for i, h in split.items() if h == "dev"),
        "heldout": sorted(i for i, h in split.items() if h == "heldout"),
    }
    split_path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return {"dev": data["dev"], "heldout": data["heldout"]}


HELDOUT_LOG = "heldout-evaluations.jsonl"


def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value!r}")
    return n


def heldout_history(log: Path, prompt_sha256: str) -> list[dict]:
    """Earlier held-out runs recorded for this prompt (any model).

    Lines that are not JSON objects (a damaged or hand-edited log) are
    skipped, never fatal: the history is a warning, not a gate.
    """
    if not log.exists():
        return []
    rows = []
    for line in log.open(encoding="utf-8"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("prompt_sha256") == prompt_sha256:
            rows.append(row)
    return rows


def run_eval(args: argparse.Namespace) -> None:
    if args.half == "heldout" and not args.confirm_final:
        raise SystemExit("held-out is scored once, for the prompt you keep: pass --confirm-final to run it "
                         "(the run is appended to the held-out log)")
    evidence = Path(args.evidence_dir).expanduser()
    log = Path(args.heldout_log).expanduser() if args.heldout_log else evidence / HELDOUT_LOG
    cands = [json.loads(line) for line in (evidence / "candidates.jsonl").open(encoding="utf-8")]
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    split = mc.read_split(Path(args.split))
    if not split:
        raise SystemExit(f"no split recorded at {args.split}; run `split` first")
    found = {k: v for k, v in mc.match_fixture(fixture, cands).items() if v["candidate"] and split.get(k) == args.half}
    items = [v["candidate"] for _, v in sorted(found.items())]
    model = mc.resolve_model(args.model)
    out_dir = Path(args.out_dir or tempfile.mkdtemp(prefix="judge-tune-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"{args.half}: {len(items)} re-found rows, model={model}, prompt={mc.JUDGE_PROMPT_SHA256[:8]}, out={out_dir}", file=sys.stderr)
    if args.half == "heldout":
        for row in heldout_history(log, mc.JUDGE_PROMPT_SHA256):
            print(f"  earlier held-out run of this prompt: {row.get('ts')} model={row.get('model')} "
                  f"agree {row.get('agree')}/{row.get('n')}", file=sys.stderr)
    started = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    totals = []
    for run in range(1, args.runs + 1):
        judged: dict[str, dict] = {}
        for i in range(0, len(items), args.batch):
            rows, failures = mc.judge_batch(items[i : i + args.batch], model, args.model)
            judged.update({r["cid"]: r for r in rows})
            for f in failures:
                print(f"  failure {f['cid']}: {f['error']}", file=sys.stderr)
        a = mc.fixture_agreement(found, judged)
        totals.append(a["agree"])
        path = out_dir / f"{args.half}-{mc.JUDGE_PROMPT_SHA256[:8]}-run{run}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for k, v in sorted(found.items()):
                row = judged.get(v["candidate"]["cid"], {})
                fh.write(json.dumps({"event": k, "hand": v["event"]["label"], "hand_rule": v["event"].get("rule_id"), **row},
                                    ensure_ascii=False) + "\n")
        if args.half == "heldout":
            # logged before the score is shown, so a held-out score can never be seen without a record of it
            entry = {"ts": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "evaluation_started": started,
                     "prompt_sha256": mc.JUDGE_PROMPT_SHA256, "model": model, "requested_model": args.model,
                     "split_salt": mc.SPLIT_SALT, "run": run, "of_runs": args.runs, "n": a["n"], "agree": a["agree"],
                     "tp": a["tp"], "fp": a["fp"], "fn": a["fn"], "rule_agree": a["rule_agree"]}
            with log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
        print(mc.agreement_line(f"{args.half} run {run}", a))
        if args.verbose:
            for k, v in sorted(found.items()):
                row = judged.get(v["candidate"]["cid"], {})
                ok = "  " if row.get("judge_label") == v["event"]["label"] else "XX"
                print(f"  {ok} {k} hand={v['event']['label']}/{v['event'].get('rule_id')} "
                      f"judge={row.get('judge_label')}/{row.get('judge_rule')} :: {row.get('judge_reason', '')[:100]}")
    conf = collections.Counter(totals)
    print(f"{args.half} prompt {mc.JUDGE_PROMPT_SHA256[:8]}: agreement per run {totals} of {len(found)}; "
          f"mean {sum(totals) / len(totals):.2f}; distribution {dict(conf)}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("split")
    ev = sub.add_parser("eval")
    for p in (sp, ev):
        p.add_argument("--fixture", default=str(mc.FIXTURE))
        p.add_argument("--split", default=str(mc.JUDGE_SPLIT))
    ev.add_argument("--half", choices=("dev", "heldout"), required=True)
    ev.add_argument("--evidence-dir", default=str(mc.DEFAULT_OUT),
                    help="where candidates.jsonl lives; read only, except that held-out runs append to its held-out log")
    ev.add_argument("--heldout-log", default=None, help=f"held-out run log; default <evidence-dir>/{HELDOUT_LOG}")
    ev.add_argument("--confirm-final", action="store_true", help="required for --half heldout")
    ev.add_argument("--out-dir", default=None, help="tuning rows go here; default a fresh temp dir")
    ev.add_argument("--model", default="sonnet")
    ev.add_argument("--runs", type=positive_int, default=1)
    ev.add_argument("--batch", type=positive_int, default=12)
    ev.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "split":
        halves = write_split(Path(args.fixture), Path(args.split))
        print(f"dev {len(halves['dev'])}, heldout {len(halves['heldout'])} -> {args.split}")
    else:
        run_eval(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
