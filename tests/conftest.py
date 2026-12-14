import pytest
import requests

from lms_telkom_mcp import runtime
from lms_telkom_mcp.auth.session import SessionCache, SessionManager
from lms_telkom_mcp.core import cache, mobile


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    cache.clear()
    monkeypatch.setattr("lms_telkom_mcp.services.file_cache.ROOT", tmp_path / "file-cache")
    monkeypatch.setattr(runtime, "sessions", SessionManager(SessionCache(tmp_path / "auth")))
    monkeypatch.setattr(mobile, "store", SessionCache(tmp_path / "auth", "mobile-token"))
    monkeypatch.setattr("lms_telkom_mcp.auth.oidc.CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "config.json").write_text(
        '{"exam_mode":{"enabled":true,"timezone":"Asia/Jakarta","schedules":[]}}'
    )
    monkeypatch.delenv("ESTSAUTHPERSISTENT", raising=False)
    monkeypatch.setenv("LMS_MOODLE_SESSION", "offline-session")
    monkeypatch.setenv("LMS_FILES_DIR", str(tmp_path))
    monkeypatch.delattr(requests.adapters.HTTPAdapter, "send")
