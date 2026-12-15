"""Loopback request boundaries, independent of authentication provider secrets."""
from __future__ import annotations

import hmac
from urllib.parse import urlsplit


def same_secret(supplied, expected):
    """Constant-time equality; compare_digest rejects non-ASCII text, which is only a mismatch."""
    return hmac.compare_digest(supplied.encode("utf-8", "surrogatepass"),
                               expected.encode("utf-8", "surrogatepass"))


def authorized_request(headers, secret, origin, *, mutation=False):
    if headers.get("Host") != urlsplit(origin).netloc:
        return False
    bearer = headers.get("Authorization", "")
    if not same_secret(bearer, "Bearer " + secret):
        return False
    supplied_origin = headers.get("Origin")
    if supplied_origin and supplied_origin != origin:
        return False
    if mutation:
        return (supplied_origin == origin
                and headers.get("Content-Type", "").split(";", 1)[0].strip() == "application/json")
    return True
