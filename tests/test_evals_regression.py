"""Run the rule-regression evals under the CI test path.

CI invokes ``pytest tests/``; the harness lives in ``evals/`` next to its
fixtures so it can be run on its own (``pytest evals/``). Re-exporting the
test functions here makes the regression gate part of the required checks
without changing the workflow.
"""

from evals.test_rule_regression import *  # noqa: F401,F403
