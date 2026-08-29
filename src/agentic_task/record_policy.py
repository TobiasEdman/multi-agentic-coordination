"""Single canonical policy for forbidden keys in shared agent records.

Every module that screens agent-authored records imports from here; no other
module may define its own copy.  Two distinct policy domains exist:

- :data:`SECRET_IDENTITY_KEYS` — keys whose values could carry secrets,
  credentials, identity material, private model reasoning, or bulk transcript
  content.  Shared records (coordination messages, governance evidence,
  continuity handoffs, client inputs, worker events) reject or redact them.
- :data:`AUTHORITY_DECISION_KEYS` — keys that would smuggle an approval or
  decision through a transport that must only carry references.  The delivery
  boundary rejects them.

The sets are deliberately assymmetric: a delivery payload may not carry a
``verdict`` but a review record obviously does; a handoff may not embed a
``transcript`` but says nothing about verdicts.  Screening is by key name at
any nesting depth, case-insensitively, after whitespace normalization.
"""

from __future__ import annotations

SECRET_IDENTITY_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "api_token",
        "apikey",
        "authorization",
        "chain_of_thought",
        "conversation",
        "credential",
        "credential_secret",
        "credentials",
        "environment_dump",
        "password",
        "private_key",
        "private_reasoning",
        "prompt",
        "prompts",
        "raw_environment",
        "reasoning",
        "secret",
        "token",
        "transcript",
        "transcripts",
    }
)

AUTHORITY_DECISION_KEYS = frozenset(
    {
        "approval",
        "approved",
        "authorize",
        "authorization",
        "from",
        "decision",
        "merge_authorized",
        "review_verdict",
        "verdict",
    }
)

__all__ = ["AUTHORITY_DECISION_KEYS", "SECRET_IDENTITY_KEYS"]
