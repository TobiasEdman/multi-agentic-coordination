#!/usr/bin/env bash
# .github/scripts/classify-pr.sh
# Vendor-neutral risk-tier classifier for the agent-review workflow.
#
# Source spec: docs/specs/tier2_multi_agent.md §C.1.
#
# Usage:
#   classify-pr.sh <base-sha> <head-sha>
#   BASE=<sha> HEAD=<sha> classify-pr.sh
#
# Output (one key=value per line, suitable for `>> $GITHUB_OUTPUT`):
#   tier=trivial|lite|full
#   lenses=["..."]                # JSON array of {quality,security,docs}
#   models=["claude"]             # JSON array; ["claude","codex"] when
#                                 # CODEX_REVIEW_ENABLED=true (repo variable)
#
# Tiers:
#   - security, governance, CI, or supply-chain paths → full (any size)
#   - LOC <=10 AND files <=5                         → trivial
#   - LOC <=100 AND files <=20                       → lite
#   - otherwise                                      → full

set -euo pipefail

BASE="${1:-${BASE:-HEAD~1}}"
HEAD="${2:-${HEAD:-HEAD}}"

# `git diff --shortstat` lines look like:
#   " 4 files changed, 17 insertions(+), 3 deletions(-)"
# Sum insertions + deletions to get total touched LOC.
LOC=$(git diff --shortstat "$BASE..$HEAD" | awk '{s+=$4+$6} END {print s+0}')
FILES=$(git diff --name-only "$BASE..$HEAD" | awk 'NF{c++} END {print c+0}')
SCRIPT_ROOT=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
# The protected-path list lives in this repository's agentic_task package.
# A consumer that copied only this script has no such module; it fails
# closed to the full tier rather than guessing which paths are protected.
if [ -f "$SCRIPT_ROOT/src/agentic_task/protected_paths.py" ]; then
  PROTECTED=$(git diff --name-only -z "$BASE..$HEAD" \
    | PYTHONPATH="$SCRIPT_ROOT/src" python3 -m agentic_task.protected_paths --null-input)
else
  PROTECTED=true
  echo "::warning title=Protected-path list unavailable::src/agentic_task/protected_paths.py is not in this repository; classifying every PR as full tier." >&2
fi

if [ "$PROTECTED" = "true" ]; then
  TIER="full"
elif [ "$LOC" -le 10 ] && [ "$FILES" -le 5 ]; then
  TIER="trivial"
elif [ "$LOC" -le 100 ] && [ "$FILES" -le 20 ]; then
  TIER="lite"
else
  TIER="full"
fi

case "$TIER" in
  trivial) LENSES='["docs"]';;
  lite)    LENSES='["quality","docs"]';;
  full)    LENSES='["quality","security","docs"]';;
esac

# Claude always; Codex only where the consumer opted in with the repository
# variable CODEX_REVIEW_ENABLED=true (the workflow passes it through). Off by
# default: a repository without OPENAI_API_KEY would otherwise bill a runner
# per lens only to report a missing credential.
if [ "${CODEX_REVIEW_ENABLED:-}" = "true" ]; then
  MODELS='["claude","codex"]'
else
  MODELS='["claude"]'
fi

printf 'tier=%s\n' "$TIER"
printf 'lenses=%s\n' "$LENSES"
printf 'models=%s\n' "$MODELS"
printf 'loc=%s\n' "$LOC"
printf 'files=%s\n' "$FILES"
