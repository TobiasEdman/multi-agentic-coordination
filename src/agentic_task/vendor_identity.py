"""Protected runtime/model-family to vendor provenance rules.

Vendor independence is an authorization property, so a caller-controlled
``vendor`` label is never sufficient.  Service-owned provisioning validates
the label against this deliberately small canonical mapping before it creates
an identity that can participate in autonomous governance.
"""

from __future__ import annotations


RUNTIME_VENDORS = {
    "claude": "anthropic",
    "codex": "openai",
    "mistral": "mistral",
}


def require_canonical_vendor(runtime: str, model_family: str, vendor: str) -> None:
    """Reject unknown or internally inconsistent vendor provenance."""

    expected = RUNTIME_VENDORS.get(runtime)
    if expected is None or vendor != expected:
        raise ValueError("runtime and vendor are not a protected canonical binding")
    if model_family != expected and not model_family.startswith(f"{expected}-"):
        raise ValueError("model family and vendor are not a protected canonical binding")
