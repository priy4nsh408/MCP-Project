"""Create or reset a write-server admin with a PBKDF2-hashed password.

Usage:
    python -m security.create_admin admin@example.com
The password is read with a hidden prompt, or from BANKING_ADMIN_PASSWORD.
"""

import getpass
import os
from argparse import ArgumentParser

from database.connection import create_schema, session_factory
from database.models import AdminDetail
from security.authentication import hash_password


def upsert_admin(email: str, password: str, factory=session_factory) -> None:
    email = email.strip()
    if not email or "@" not in email:
        raise ValueError("a valid admin email is required")
    hashed = hash_password(password)
    with factory.begin() as session:
        admin = session.get(AdminDetail, email)
        if admin is None:
            session.add(AdminDetail(email=email, password=hashed))
        else:
            admin.password = hashed


def main() -> None:
    parser = ArgumentParser(description="Create or reset a banking write admin.")
    parser.add_argument("email")
    args = parser.parse_args()

    password = os.environ.get("BANKING_ADMIN_PASSWORD") or getpass.getpass(
        "New admin password: "
    )
    create_schema()
    upsert_admin(args.email, password)
    print(f"Admin {args.email.strip()} saved with a hashed password.")


if __name__ == "__main__":
    main()
