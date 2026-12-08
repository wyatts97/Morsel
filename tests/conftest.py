"""Test setup: a throwaway database, the rule-based parser instead of an AI model, and no voice.

Run with:  pip install pytest  &&  python -m pytest
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

_tmp = tempfile.mkdtemp(prefix="morsel-test-")
os.environ.update(
    DB_PATH=str(Path(_tmp) / "test.db"),
    LLM_BASE_URL="mock",
    WHISPER_MODEL="off",
    APP_TOKEN="legacy-app-token-0123456789",
    REGISTRATION="invite",
    PUBLIC_URL="",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from server import app as app_module, auth  # noqa: E402

APP = {"X-Requested-With": "morsel"}


def client() -> TestClient:
    """A browser of its own, with its own cookies."""
    return TestClient(app_module.app, headers=APP)


@pytest.fixture(scope="session")
def admin() -> TestClient:
    c = client()
    r = c.post("/api/auth/setup", json={"username": "alice", "password": "alice-password", "code": auth.setup_code()})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture(scope="session")
def bob(admin) -> TestClient:
    code = admin.post("/api/admin/invites").json()["code"]
    c = client()
    r = c.post("/api/auth/register", json={"username": "bob", "password": "bob-password", "invite": code})
    assert r.status_code == 200, r.text
    return c
