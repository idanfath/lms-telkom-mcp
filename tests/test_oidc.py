import pytest
import requests

from lms_telkom_mcp.auth import oidc
from lms_telkom_mcp.core.config import LMS_DOMAIN, LMS_OIDC_URL


def test_config_permissions_and_precedence(monkeypatch):
    oidc.CONFIG_PATH.write_text('{"estsauthpersistent": "fixture"}')
    oidc.CONFIG_PATH.chmod(0o644)
    with pytest.raises(oidc.LoginRequired):
        oidc.configured_session()
    oidc.CONFIG_PATH.chmod(0o600)
    assert oidc.configured_session() == "fixture"
    monkeypatch.setenv("ESTSAUTHPERSISTENT", "override")
    assert oidc.configured_session() == "override"


@pytest.mark.parametrize("value", ["", "  ", "foo;bar", "a\r\nb"])
def test_invalid_config_never_opens_session(monkeypatch, value):
    monkeypatch.setenv("ESTSAUTHPERSISTENT", value)
    with pytest.raises(oidc.LoginRequired):
        oidc.sign_in()


@pytest.mark.parametrize(
    "callback",
    [
        f"https://{LMS_DOMAIN}/auth/oidc/",
        f"https://{LMS_DOMAIN}/other/",
        "https://outside.example/auth/oidc/",
        f"http://{LMS_DOMAIN}/auth/oidc/",
    ],
)
def test_callback_validation_and_cookie_scope(monkeypatch, callback):
    monkeypatch.setenv("ESTSAUTHPERSISTENT", "fixture")
    calls = []

    def send(adapter, request, **kwargs):
        calls.append(request)
        response = requests.Response()
        response.url = request.url
        response.request = request
        response._content_consumed = True
        response._content = b""
        response.status_code = 200
        if request.url == LMS_OIDC_URL:
            response.status_code = 302
            response.headers["Location"] = f"https://{oidc.LOGIN_HOST}/login"
        elif request.url.startswith(f"https://{oidc.LOGIN_HOST}/"):
            response._content = f'<form method="post" action="{callback}"><input name="code" value="dummy"><input name="state" value="dummy"></form>'.encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    # The mock intentionally returns no MoodleSession on the final callback.
    with pytest.raises((ValueError, oidc.LoginRequired)):
        oidc.sign_in()
    assert "Cookie" not in calls[0].headers
    assert calls[1].headers["Cookie"] == "ESTSAUTHPERSISTENT=fixture"
    if callback == f"https://{LMS_DOMAIN}/auth/oidc/":
        assert len(calls) == 3
        assert calls[2].method == "POST"
        assert "Cookie" not in calls[2].headers
    else:
        assert len(calls) == 2
