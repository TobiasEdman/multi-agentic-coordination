"""Surrogate model of the code — predicts a dry-run's outcome from the diff.

Route C, step 4-5: the executable dry-run (``dryrun.py``) is the oracle that
labels ``(change -> outcome)`` pairs; this module learns a cheap model that
*predicts* whether a change would pass, without running the suite. Used as a
pre-filter: trust the surrogate when it is confident, fall back to the real
dry-run when it is not.

Deliberately dependency-free (pure-Python logistic regression) so the
vendor-neutral CLI keeps its single `typer` dependency. The model is small and
interpretable; the point is not raw accuracy but a trained predictor that
beats the majority-class baseline on held-out changes.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Optional

FEATURE_NAMES = [
    "n_added",
    "n_removed",
    "n_files",
    "touches_test",
    "added_comment_lines",
    "added_digit_runs",
    "removed_digit_runs",
    "kw_return",
    "kw_assert",
    "kw_compare",
    "kw_control",
]

_DIGIT_RUN = re.compile(r"\d+")
_TEST_FILE = re.compile(r"(?:(?:^|/)test_|_test\.|\.test\.|/tests?/|\.spec\.)", re.I)


def featurize(patch_text: str) -> list[float]:
    """Fixed-order numeric feature vector for a unified diff. Repo-agnostic:
    only the shape of the change, never repo-specific paths."""
    added, removed, files = [], [], set()
    for line in patch_text.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            if line.startswith("+++ ") and len(line) > 6:
                files.add(line[6:].strip())
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])

    added_text = "\n".join(added)
    return [
        float(len(added)),
        float(len(removed)),
        float(len(files)),
        1.0 if any(_TEST_FILE.search(f) for f in files) else 0.0,
        float(sum(1 for l in added if l.strip().startswith("#"))),
        float(sum(len(_DIGIT_RUN.findall(l)) for l in added)),
        float(sum(len(_DIGIT_RUN.findall(l)) for l in removed)),
        float(added_text.count("return")),
        float(added_text.count("assert")),
        float(added_text.count("==") + added_text.count("!=")),
        float(
            len(re.findall(r"\b(?:if|else|elif|for|while)\b", added_text))
        ),
    ]


class Surrogate:
    """Logistic-regression classifier over the diff features. Standardises
    inputs (mean/std stored with the weights) for stable training."""

    def __init__(self) -> None:
        self.weights: list[float] = []
        self.bias: float = 0.0
        self.mean: list[float] = []
        self.std: list[float] = []
        self.feature_names: list[str] = list(FEATURE_NAMES)

    # --- training ----------------------------------------------------------
    def fit(
        self, X: list[list[float]], y: list[int], epochs: int = 400, lr: float = 0.1
    ) -> "Surrogate":
        n, d = len(X), len(X[0])
        self.mean = [sum(row[j] for row in X) / n for j in range(d)]
        self.std = [
            (sum((row[j] - self.mean[j]) ** 2 for row in X) / n) ** 0.5 or 1.0
            for j in range(d)
        ]
        Xs = [self._standardize(row) for row in X]
        self.weights = [0.0] * d
        self.bias = 0.0
        for _ in range(epochs):
            gw = [0.0] * d
            gb = 0.0
            for row, label in zip(Xs, y):
                p = self._sigmoid(self._raw(row))
                err = p - label
                for j in range(d):
                    gw[j] += err * row[j]
                gb += err
            for j in range(d):
                self.weights[j] -= lr * gw[j] / n
            self.bias -= lr * gb / n
        return self

    # --- inference ---------------------------------------------------------
    def predict_proba(self, patch_text: str) -> float:
        """P(passed) for a change given its diff."""
        row = self._standardize(featurize(patch_text))
        return self._sigmoid(self._raw(row))

    def predict(self, patch_text: str, threshold: float = 0.5) -> bool:
        return self.predict_proba(patch_text) >= threshold

    # --- persistence -------------------------------------------------------
    def save(self, path: Path) -> None:
        Path(path).write_text(
            json.dumps(
                {
                    "weights": self.weights,
                    "bias": self.bias,
                    "mean": self.mean,
                    "std": self.std,
                    "feature_names": self.feature_names,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: Path) -> "Surrogate":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        m = cls()
        m.weights = d["weights"]
        m.bias = d["bias"]
        m.mean = d["mean"]
        m.std = d["std"]
        m.feature_names = d.get("feature_names", list(FEATURE_NAMES))
        return m

    # --- internals ---------------------------------------------------------
    def _standardize(self, row: list[float]) -> list[float]:
        return [(row[j] - self.mean[j]) / self.std[j] for j in range(len(row))]

    def _raw(self, row: list[float]) -> float:
        return self.bias + sum(w * x for w, x in zip(self.weights, row))

    @staticmethod
    def _sigmoid(z: float) -> float:
        if z < -60:
            return 0.0
        if z > 60:
            return 1.0
        return 1.0 / (1.0 + math.exp(-z))
