"""Shared test-environment contract for the seeded admin account.

The production bootstrap settings may be overridden by a developer's personal
.env file. Tests seed ``INITIAL_USERS`` with fixed credentials, so the login
fixtures must use those same deterministic credentials regardless of local
bootstrap overrides. ``tests/conftest.py`` enforces that contract; this test
locks it down explicitly.
"""

from app.config import settings
from app.core.seed import INITIAL_USERS


def test_bootstrap_admin_test_credentials_are_deterministic() -> None:
    admin = next(user for user in INITIAL_USERS if user["role"] == "ADMIN")

    assert settings.bootstrap_admin_email == admin["email"]
    assert settings.bootstrap_admin_password == admin["password"]
