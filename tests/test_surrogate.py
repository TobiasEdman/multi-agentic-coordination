"""Tests for the surrogate model — features, learning, and persistence.

Kept oracle-free (no dry_run) so the unit tests are fast; the end-to-end
bootstrap+train+evaluate path is exercised by scripts/train_surrogate.py.
"""
from agentic_task.surrogate import FEATURE_NAMES, Surrogate, featurize


def test_featurize_shape_and_values():
    diff = "+++ b/x.py\n+# a comment\n-VALUE = 1\n+VALUE = 2\n"
    f = featurize(diff)
    assert len(f) == len(FEATURE_NAMES)
    idx = {n: i for i, n in enumerate(FEATURE_NAMES)}
    assert f[idx["n_added"]] == 2          # "# a comment", "VALUE = 2"
    assert f[idx["n_removed"]] == 1        # "VALUE = 1"
    assert f[idx["n_files"]] == 1
    assert f[idx["added_comment_lines"]] == 1
    assert f[idx["added_digit_runs"]] == 1   # the 2 in VALUE = 2
    assert f[idx["removed_digit_runs"]] == 1 # the 1 in VALUE = 1


def _separable_dataset():
    # class 1 iff feature 0 is high; other features are noise dimensions.
    X, y = [], []
    for a in range(10):
        X.append([2.0, float(a % 3), 0, 0, 0, 0, 0, 0, 0, 0, 0])
        y.append(1)
        X.append([-2.0, float(a % 3), 0, 0, 0, 0, 0, 0, 0, 0, 0])
        y.append(0)
    return X, y


def test_surrogate_learns_separable_problem():
    X, y = _separable_dataset()
    m = Surrogate().fit(X, y, epochs=300)
    preds = [
        (m._sigmoid(m._raw(m._standardize(row))) >= 0.5) == bool(label)
        for row, label in zip(X, y)
    ]
    assert sum(preds) / len(preds) >= 0.9


def test_save_load_roundtrip(tmp_path):
    X, y = _separable_dataset()
    m = Surrogate().fit(X, y, epochs=100)
    p = tmp_path / "model.json"
    m.save(p)
    m2 = Surrogate.load(p)
    assert m2.weights == m.weights
    assert m2.bias == m.bias
    # identical prediction on the same diff
    diff = "+++ b/x.py\n+# ok\n"
    assert m2.predict_proba(diff) == m.predict_proba(diff)
