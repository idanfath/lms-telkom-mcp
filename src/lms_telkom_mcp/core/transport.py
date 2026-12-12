"""Destination checks shared by authenticated HTTP sessions."""

from urllib.parse import urlsplit

import requests


def checked_host(url):
    """Accept only unambiguous HTTPS authorities on the default port."""
    parts = urlsplit(url)
    host = parts.hostname
    if (
        parts.scheme != "https"
        or not host
        or not host.isascii()
        or parts.netloc.lower() not in (host, f"{host}:443")
        or any(c in host for c in "\\% @")
    ):
        raise ValueError("Refusing invalid HTTPS destination.")
    return host


class RestrictedSession(requests.Session):
    def __init__(self, *hosts):
        super().__init__()
        self.allowed_hosts = frozenset(hosts)

    def send(self, request, **kwargs):
        # Requests calls send again for every redirect, after preparing its URL.
        if checked_host(request.url) not in self.allowed_hosts:
            raise ValueError("Refusing unexpected HTTP destination.")
        return super().send(request, **kwargs)
