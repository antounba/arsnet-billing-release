"""Pytest fixtures: isolated SQLite database and TestClient per test."""
from __future__ import annotations

import os
import re
import secrets

from cryptography.fernet import Fernet

# Configure test environment BEFORE importing app modules
os.environ["APP_ENV"] = "testing"
os.environ["APP_DEBUG"] = "false"
os.environ["APP_SECRET_KEY"] = secrets.token_urlsafe(48)
os.environ["APP_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ["LOGIN_MAX_ATTEMPTS"] = "3"
os.environ["LOGIN_WINDOW_SECONDS"] = "60"

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import SessionLocal, reset_engine
from app.main import create_app
from app.migrations import create_user, init_db
from app.security import get_login_limiter, reset_crypto


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "test.db"
    os.environ["DATA_DIR"] = str(tmp_path)
    os.environ["DATABASE_PATH"] = str(db_path)
    os.environ["BACKUP_DIR"] = str(tmp_path / "backups")
    os.environ["LOG_DIR"] = str(tmp_path / "logs")
    os.environ["INITIAL_ADMIN_USERNAME"] = ""
    os.environ["INITIAL_ADMIN_PASSWORD"] = ""

    get_settings.cache_clear()
    reset_crypto()
    reset_engine(f"sqlite:///{db_path.as_posix()}")

    # Reset login rate limiter state between tests
    limiter = get_login_limiter()
    limiter._hits.clear()

    init_db()
    db = SessionLocal()
    try:
        create_user(db, "admin", "Admin1234!", "superadmin", "Super Admin")
        create_user(db, "kasir", "Kasir1234!", "kasir", "Kasir Loket")
    finally:
        db.close()

    app = create_app()
    # Refresh templating settings global & brand cache
    from app import templating
    templating.templates.env.globals["settings"] = get_settings()
    templating.invalidate_brand_cache()

    with TestClient(app) as c:
        yield c


def extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html) or re.search(
        r'name="csrf-token"\s+content="([^"]+)"', html
    )
    assert m, "CSRF token not found in response HTML"
    return m.group(1)


def login_as(client: TestClient, username: str = "admin", password: str = "Admin1234!") -> str:
    r = client.get("/login")
    assert r.status_code == 200
    csrf = extract_csrf(r.text)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303, f"Login failed: {resp.status_code}"
    # Fetch dashboard to get the rotated session CSRF token
    dash = client.get("/")
    assert dash.status_code == 200
    return extract_csrf(dash.text)
