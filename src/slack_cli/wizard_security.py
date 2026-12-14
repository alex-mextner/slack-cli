"""Loopback request boundaries, independent of authentication provider secrets."""
from __future__ import annotations

import hmac
from urllib.parse import urlsplit


def authorized_request(headers, secret, origin, *, mutation=False):
    if headers.get("Host") != urlsplit(origin).netloc:
        return False
    bearer = headers.get("Authorization", "")
    if not hmac.compare_digest(bearer, "Bearer " + secret):
        return False
    supplied_origin = headers.get("Origin")
    if supplied_origin and supplied_origin != origin:
        return False
    if mutation:
        return (supplied_origin == origin
                and headers.get("Content-Type", "").split(";", 1)[0].strip() == "application/json")
    return True
