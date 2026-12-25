"""What every HTTP client of the tool shares: its user agent and its refusal of redirects."""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from urllib.request import HTTPRedirectHandler


def installed_version():
    try:
        return version("glide-slack-cli")
    except PackageNotFoundError:
        return "source"


USER_AGENT = "glide-slack-cli/" + installed_version()


class NoRedirect(HTTPRedirectHandler):
    """Never follow a redirect: a credential goes only to the host it was issued for.

    The redirect then reaches the caller as an HTTPError, or as the error that `rejected`
    makes from its status.
    """

    def __init__(self, rejected=None):
        self.rejected = rejected

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.rejected:
            raise self.rejected(code)
        return None
