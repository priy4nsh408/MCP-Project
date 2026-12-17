import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from typing import Any

from sqlalchemy import MetaData, Table, inspect, select
from sqlalchemy.exc import SQLAlchemyError

from services.errors import AuthenticationError


ADMIN_TABLE = "Admin_details"
KNOWN_ROLES = frozenset({"writer", "admin"})
PBKDF2_PREFIX = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 600_000


@dataclass(frozen=True)
class Principal:
    actor_id: str
    role: str


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Return a ``pbkdf2_sha256$iterations$salt$hex`` string for Admin_details."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_hex(16)
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), iterations
    ).hex()
    return f"{PBKDF2_PREFIX}${iterations}${salt}${derived}"


def _password_matches(stored_password: str, supplied_password: str) -> bool:
    if stored_password.startswith(f"{PBKDF2_PREFIX}$"):
        try:
            _, iterations_text, salt, expected = stored_password.split("$", 3)
            derived = hashlib.pbkdf2_hmac(
                "sha256",
                supplied_password.encode(),
                salt.encode(),
                int(iterations_text),
            ).hex()
        except (TypeError, ValueError):
            return False
        return hmac.compare_digest(derived, expected)
    # Legacy plain-text rows still work; create new admins with hash_password.
    return hmac.compare_digest(
        stored_password.encode(), supplied_password.encode()
    )


def configured_role() -> str:
    """Return the role granted to this write-server process."""
    role = os.environ.get("BANKING_WRITE_ROLE", "").strip().lower()
    if not role:
        raise AuthenticationError("BANKING_WRITE_ROLE must be configured")
    if role not in KNOWN_ROLES:
        raise AuthenticationError(
            f"BANKING_WRITE_ROLE must be one of {sorted(KNOWN_ROLES)}"
        )
    return role


def authenticate(
    email: Any, password: Any, session_factory: Any
) -> Principal:
    """Check the supplied admin credentials against the Admin_details table.

    Every failure raises AuthenticationError with a message that does not
    reveal whether the email or the password was wrong.
    """
    if not isinstance(email, str) or not isinstance(password, str):
        raise AuthenticationError("admin email and password are required")
    email = email.strip()
    if not email or not password:
        raise AuthenticationError("admin email and password are required")

    try:
        with session_factory() as session:
            inspector = inspect(session.bind)
            if not inspector.has_table(ADMIN_TABLE):
                raise AuthenticationError("admin credentials are not configured")
            admin_columns = {
                column["name"] for column in inspector.get_columns(ADMIN_TABLE)
            }
            password_column = (
                "password" if "password" in admin_columns else "password_hash"
            )
            if "email" not in admin_columns or password_column not in admin_columns:
                raise AuthenticationError("admin credentials are not configured")

            admin_table = Table(ADMIN_TABLE, MetaData(), autoload_with=session.bind)
            admin = session.execute(
                select(admin_table.c.email, admin_table.c[password_column]).where(
                    admin_table.c.email == email
                )
            ).one_or_none()
    except SQLAlchemyError as error:
        raise AuthenticationError("admin credential lookup failed") from error

    if admin is None or not admin[1] or not _password_matches(admin[1], password):
        raise AuthenticationError("write authentication failed")

    return Principal(actor_id=email, role=configured_role())
