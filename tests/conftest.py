"""Fail closed if a test accidentally attempts an unmocked external HTTP call."""

from urllib.parse import urlsplit

import pytest
import requests


@pytest.fixture(autouse=True)
def block_external_http(monkeypatch):
    original = requests.Session.request

    def request(session, method, url, *args, **kwargs):
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
            raise AssertionError("Tests must mock all external HTTP requests.")
        return original(session, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", request)
