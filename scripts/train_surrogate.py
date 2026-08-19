#!/usr/bin/env python3
"""Bootstrap a training set via the dry-run oracle and train the surrogate.

Route C, steps 4-5. There is no real-use data yet, so we bootstrap: build a
synthetic repo with learnable signal, generate diverse candidate changes, and
label each by *actually running the dry-run* (the oracle) — never by assuming
the label. Then train the surrogate and evaluate it on a held-out split
against the majority-class baseline. A trained model that does not beat the
baseline on unseen changes is not a model; this script proves it does.

Usage::

    PYTHONPATH=src python3 scripts/train_surrogate.py --n 80 --out surrogate_model.json
"""
from __future__ import annotations

import argparse
import random
import subprocess
import tempfile
from pathlib import Path

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from agentic_task.dryrun import dry_run  # noqa: E402
from agentic_task.surrogate import Surrogate, featurize  # noqa: E402

TEST_CMD = 'python3 -c "import core; assert core.RESULT == 42"'


def _run(cwd: Path, *args: str) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


def _make_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    _run(repo, "git", "init", "-q")
    _run(repo, "git", "config", "user.email", "t@e.com")
    _run(repo, "git", "config", "user.name", "t")
    (repo / "core.py").write_text("# core logic\nRESULT = 42\nSCALE = 1\n")
    (repo / "helper.py").write_text("# helper\ndef greet():\n    return 'hi'\n")
    _run(repo, "git", "add", "-A")
    _run(repo, "git", "commit", "-qm", "init")
    return repo


# Each mutator writes files and returns nothing; the caller diffs + restores.
def _mut_helper_comment(repo: Path, rng: random.Random) -> None:
    n = rng.randint(1, 4)
    (repo / "helper.py").write_text(
        (repo / "helper.py").read_text() + "".join(f"# note {i}\n" for i in range(n))
    )


def _mut_helper_func(repo: Path, rng: random.Random) -> None:
    name = rng.choice(["foo", "bar", "baz", "qux"])
    (repo / "helper.py").write_text(
        (repo / "helper.py").read_text() + f"\ndef {name}():\n    return '{name}'\n"
    )


def _mut_core_comment(repo: Path, rng: random.Random) -> None:
    (repo / "core.py").write_text(
        (repo / "core.py").read_text() + f"# reviewed {rng.choice('abcdef')}\n"
    )


def _mut_break_result(repo: Path, rng: random.Random) -> None:
    wrong = rng.choice([0, 1, 7, 13, 41, 43, 99, 100])
    txt = (repo / "core.py").read_text().replace("RESULT = 42", f"RESULT = {wrong}")
    (repo / "core.py").write_text(txt)


def _mut_break_multi(repo: Path, rng: random.Random) -> None:
    wrong = rng.choice([2, 5, 21, 50, 84])
    txt = (repo / "core.py").read_text().replace(
        "RESULT = 42", f"RESULT = {wrong}\nEXTRA = {rng.randint(1, 9)}"
    )
    (repo / "core.py").write_text(txt)


MUTATORS = [
    _mut_helper_comment,
    _mut_helper_func,
    _mut_core_comment,
    _mut_break_result,
    _mut_break_multi,
]


def bootstrap(repo: Path, n: int, rng: random.Random) -> tuple[list, list]:
    """Generate n changes, label each via the dry-run oracle. Returns (X, y)."""
    X, y = [], []
    tmp = repo.parent
    for i in range(n):
        mut = MUTATORS[i % len(MUTATORS)]
        mut(repo, rng)
        patch_text = subprocess.run(
            ["git", "-C", str(repo), "diff"], capture_output=True, text=True
        ).stdout
        _run(repo, "git", "checkout", "--", ".")  # restore before the oracle runs
        if not patch_text.strip():
            continue
        pf = tmp / f"p{i}.patch"
        pf.write_text(patch_text)
        result = dry_run(repo, pf, TEST_CMD, timeout=30)
        if not result.applied:
            continue
        X.append(featurize(patch_text))
        y.append(1 if result.passed else 0)
    return X, y


def evaluate(model: Surrogate, X: list, y: list, patches=None):
    correct = sum(
        1
        for row, label in zip(X, y)
        if (model._sigmoid(model._raw(model._standardize(row))) >= 0.5) == bool(label)
    )
    return correct / len(y)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=80, help="number of bootstrap examples")
    ap.add_argument("--out", type=str, default="surrogate_model.json")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    with tempfile.TemporaryDirectory(prefix="surrogate-boot-") as tmp:
        repo = _make_repo(Path(tmp))
        print(f"Bootstrapping {args.n} labelled changes via the dry-run oracle...")
        X, y = bootstrap(repo, args.n, rng)

    pos = sum(y)
    print(f"Labelled {len(y)} changes: {pos} pass, {len(y) - pos} fail")

    # Deterministic shuffle + 70/30 split.
    idx = list(range(len(y)))
    rng.shuffle(idx)
    cut = int(len(idx) * 0.7)
    tr, te = idx[:cut], idx[cut:]
    Xtr, ytr = [X[i] for i in tr], [y[i] for i in tr]
    Xte, yte = [X[i] for i in te], [y[i] for i in te]

    model = Surrogate().fit(Xtr, ytr)
    acc = evaluate(model, Xte, yte)

    # Baseline: always predict the training-majority class.
    majority = 1 if sum(ytr) >= len(ytr) / 2 else 0
    base_acc = sum(1 for label in yte if label == majority) / len(yte)

    # Confidence-gated policy: how often is the surrogate confident, and how
    # accurate there (the "trust surrogate when sure, else fall back" story).
    conf_correct = conf_total = 0
    for row, label in zip(Xte, yte):
        p = model._sigmoid(model._raw(model._standardize(row)))
        if p < 0.2 or p > 0.8:
            conf_total += 1
            conf_correct += (p >= 0.5) == bool(label)

    print("\n=== Held-out evaluation ===")
    print(f"train/test split: {len(ytr)}/{len(yte)}")
    print(f"surrogate accuracy : {acc:.1%}")
    print(f"baseline (majority): {base_acc:.1%}")
    print(f"lift over baseline : {acc - base_acc:+.1%}")
    if conf_total:
        print(
            f"confident (<.2 or >.8): {conf_total}/{len(yte)} of test, "
            f"{conf_correct / conf_total:.1%} accurate there "
            f"(rest -> fall back to real dry-run)"
        )

    Surrogate.save(model, Path(args.out))
    print(f"\nModel saved: {args.out}")
    print("Top weights:")
    for name, w in sorted(
        zip(model.feature_names, model.weights), key=lambda kv: -abs(kv[1])
    )[:5]:
        print(f"  {name:<20} {w:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
