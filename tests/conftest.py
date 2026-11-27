"""Test setup: point the app at a throwaway SQLite file before any app
module is imported, and give every test a fresh empty schema.

No external Postgres is needed for these tests.
"""

import os
import tempfile

_fd, _DB_PATH = tempfile.mkstemp(suffix=".sqlite3")
os.close(_fd)
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_PATH}"

import pytest  # noqa: E402

import app.models  # noqa: F401 — registers every model on Base before create_all
from app.database import Base, SessionLocal, engine  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def client(_fresh_db):
    """TestClient logged in as an admin.

    The auth middleware protects every route except /login, /setup and
    /health, so tests that hit the app need a signed session cookie. The
    admin is created after the fresh schema so the cookie's user exists.
    """
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import User, UserRole
    from app.services.passwords import hash_password
    from app.services.sessions import COOKIE_NAME, make_session_cookie

    db = SessionLocal()
    admin = User(
        email="admin@example.com",
        password_hash=hash_password("admin-password"),
        display_name="Admin",
        role=UserRole.ADMIN,
        is_active=True,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    db.close()
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(admin.id))
    return c


def pytest_sessionfinish(session, exitstatus):
    try:
        os.unlink(_DB_PATH)
    except OSError:
        pass
