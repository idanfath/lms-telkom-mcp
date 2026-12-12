import base64
import json
import time
from unittest.mock import Mock

import jwt
import pytest
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from lms_telkom_mcp import runtime
from lms_telkom_mcp.api import access, sync
from lms_telkom_mcp.auth import oidc, session


@pytest.fixture(scope="module")
def device():
    return rsa.generate_private_key(65537, 3072)


@pytest.fixture
def data(device):
    der = device.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return {"public_key": base64.b64encode(der).decode()}


@pytest.fixture
def api(monkeypatch, tmp_path, device):
    manager = runtime.sessions
    monkeypatch.setattr(sync, "manager", manager)
    monkeypatch.setattr(session, "sign_in", lambda: pytest.fail("Sync must never log in"))
    monkeypatch.setattr(session, "validate", lambda value: value == "moodle-fixture")
    with manager.cache.lock():
        manager.cache.write("moodle-fixture")
    keys = Mock()
    keys.get_signing_key_from_jwt.return_value.key = device.public_key()
    monkeypatch.setattr(access, "verifier", lambda: ("issuer", "aud", "me@example.org", keys))
    now = int(time.time())
    assertion = jwt.encode(
        {"iss": "issuer", "aud": ["aud"], "iat": now, "exp": now + 300, "email": "me@example.org"},
        device,
        algorithm="RS256",
    )
    with TestClient(
        sync.app, headers={"Cf-Access-Jwt-Assertion": assertion, "Origin": access.EXTENSION_ORIGIN}
    ) as client:
        yield client


def test_require_owner_and_extension(api, device):
    assert api.get("/").status_code == 200
    assert api.post("/v1/status", headers={"Origin": "https://example.org"}).status_code == 403
    assert api.post("/v1/status", headers={"Cf-Access-Jwt-Assertion": "bad"}).status_code == 403
    now = int(time.time())
    for wrong in (
        {"aud": "wrong"},
        {"iss": "wrong"},
        {"email": "other@example.org"},
        {"exp": now - 5},
    ):
        token = jwt.encode(
            {
                "iss": "issuer",
                "aud": "aud",
                "iat": now,
                "exp": now + 30,
                "email": "me@example.org",
                **wrong,
            },
            device,
            algorithm="RS256",
        )
        assert api.post("/v1/status", headers={"Cf-Access-Jwt-Assertion": token}).status_code == 403
    api.headers.pop("Cf-Access-Jwt-Assertion")
    assert api.post("/v1/status").status_code == 401


def test_pair_and_validate_every_transfer(api, data, device, monkeypatch):
    nonce = "a" * 32
    request = dict(data, nonce=nonce)
    assert api.post("/v1/sync", json=request).json()["code"] == "PAIR_REQUIRED"
    assert api.post("/v1/pair", json=data).json()["code"] == "READY"
    assert api.post("/v1/status").json()["code"] == "READY"
    resp = api.post("/v1/sync", json=request)
    assert "no-store" in resp.headers["Cache-Control"]
    assert "moodle-fixture" not in resp.text
    payload = json.loads(
        device.decrypt(
            base64.b64decode(resp.json()["sealed"]),
            padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
    )
    assert payload["nonce"] == nonce
    assert payload["session"] == "moodle-fixture"
    assert time.time() < payload["expires"] <= time.time() + 30
    monkeypatch.setattr(session, "validate", lambda token: False)
    assert api.post("/v1/sync", json=request).json() == {"code": "SESSION_EXPIRED"}
    monkeypatch.setattr(session, "validate", Mock(side_effect=requests.Timeout))
    assert api.post("/v1/sync", json=request).json() == {"code": "VALIDATION_FAILED"}


def test_no_replacement(api, data):
    sync.device_path().write_text("existing")
    assert api.post("/v1/pair", json=data).json()["code"] == "DEVICE_MISMATCH"
    assert api.post("/v1/sync", json=dict(data, nonce="0" * 32)).json()["code"] == "DEVICE_MISMATCH"
    assert sync.device_path().read_text() == "existing"


def test_exam_starts_while_validating(api, data, monkeypatch):
    api.post("/v1/pair", json=data)

    def validate(value):
        oidc.CONFIG_PATH.write_text(
            json.dumps(
                {
                    "exam_mode": {
                        "enabled": True,
                        "timezone": "Asia/Jakarta",
                        "schedules": [
                            {
                                "name": "Final",
                                "start": "2020-01-01 00:00",
                                "end": "2099-01-01 00:00",
                            }
                        ],
                    }
                }
            )
        )
        return True

    monkeypatch.setattr(session, "validate", validate)
    result = api.post("/v1/sync", json=dict(data, nonce="0" * 32)).json()
    assert result["code"] == "EXAM_MODE_ACTIVE" and "sealed" not in result
    assert api.post("/v1/status").json() == result
    assert api.post("/v1/pair", json=data).json() == result
    oidc.CONFIG_PATH.write_text("bad")
    assert api.post("/v1/status").json()["code"] == "EXAM_CONFIG_INVALID"


def test_custom_extension_origin(api, monkeypatch):
    monkeypatch.setenv("LMS_EXTENSION_ID", "a" * 32)
    assert api.post("/v1/status").status_code == 403
    headers = {"Origin": "chrome-extension://" + "a" * 32}
    assert api.post("/v1/status", headers=headers).status_code == 200
    monkeypatch.setenv("LMS_EXTENSION_ID", "*")
    assert api.post("/v1/status", headers=headers).status_code == 503
