from __future__ import annotations

import pytest

from agentic_task.http_worker import _validate_request

NONCE = "0" * 32
URL = "https://api.github.com/repos/owner/repo/pulls/41/merge"


def _request(**extra):
    value = {
        "nonce": NONCE, "method": "GET", "url": URL, "headers": {"Accept": "x"},
        "has_body": False, "deadline": 1e18, "max_response_bytes": 1024,
    }
    value.update(extra)
    return value


@pytest.mark.parametrize(
    "method,has_body",
    [("GET", False), ("POST", True), ("POST", False), ("DELETE", False), ("PUT", True),
     ("PATCH", True)],
)
def test_the_admitted_verbs_are_accepted(method, has_body):
    assert _validate_request(_request(method=method, has_body=has_body)) is not None


@pytest.mark.parametrize(
    "method", ["HEAD", "OPTIONS", "TRACE", "CONNECT", "get", "put", "patch", "", "GET "]
)
def test_every_other_verb_is_refused(method):
    """The helper is an allowlist, so an unknown or oddly cased verb cannot pass."""
    with pytest.raises(ValueError, match="method or URL"):
        _validate_request(_request(method=method))


def test_a_bodyless_put_is_refused():
    """PUT exists here only to integrate a pull request, which always has a body.

    Admitting a bodyless PUT would make the verb usable as a bare trigger
    against any allowlisted URL, which is not what it was widened for.
    """
    with pytest.raises(ValueError, match="PUT must carry a body"):
        _validate_request(_request(method="PUT", has_body=False))


def test_a_delete_with_a_body_is_still_refused():
    with pytest.raises(ValueError, match="DELETE must be bodyless"):
        _validate_request(_request(method="DELETE", has_body=True))


def test_a_bodyless_patch_is_refused():
    with pytest.raises(ValueError, match="PATCH must carry a body"):
        _validate_request(_request(method="PATCH", has_body=False))


@pytest.mark.parametrize(
    "url",
    [
        "ftp://api.github.com/x",
        "https://user:pw@api.github.com/x",
        "https://",
        "notaurl",
    ],
)
def test_an_unusable_url_is_refused_for_an_admitted_verb(url):
    """Widening the verb set must not widen what a PUT can be aimed at."""
    with pytest.raises(ValueError, match="URL"):
        _validate_request(_request(method="PUT", has_body=True, url=url))


def test_an_unknown_field_is_refused():
    with pytest.raises(ValueError, match="invalid HTTP helper request"):
        _validate_request(_request(method="PUT", has_body=True, extra="x"))


@pytest.mark.parametrize("nonce", ["", "0" * 31, "0" * 33, "g" * 32, 123])
def test_a_malformed_nonce_is_refused(nonce):
    with pytest.raises(ValueError, match="nonce"):
        _validate_request(_request(nonce=nonce))
