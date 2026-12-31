"""Set or rotate one synthetic seed account's password using the initializer role."""

import argparse
import getpass
import sys
import warnings

from sqlalchemy import delete, update

from app.db.initialize import InitSettings, owner_engine
from app.db.models import Session, User
from app.db.seed import MANAGER, REQUESTER, SUPPORT
from app.db.seed_enterprise import ACTIVE_DEMO_ACCOUNTS
from app.services.credentials import MAX_PASSWORD_LENGTH, PASSWORDS

# Preserve the three T03 baseline accounts for minimal-fixture callers and tests.
ACCOUNTS = {"demo.manager": MANAGER, "demo.requester": REQUESTER, "demo.support": SUPPORT}
ALL_ACCOUNTS = {**ACCOUNTS, **ACTIVE_DEMO_ACCOUNTS}


def set_password(settings: InitSettings, login: str, password: str) -> None:
    if not 15 <= len(password) <= MAX_PASSWORD_LENGTH or not password.strip():
        raise ValueError("Invalid demo password length")
    if login not in ALL_ACCOUNTS:
        raise ValueError("Unknown or inactive demo account")
    user_id = ALL_ACCOUNTS[login]
    password_hash = PASSWORDS.hash(password)
    with owner_engine(settings) as engine, engine.begin() as db:
        db.execute(
            update(User)
            .where(User.id == user_id, User.login == login, User.active.is_(True))
            .values(password_hash=password_hash)
            .returning(User.id)
        ).scalar_one()
        db.execute(delete(Session).where(Session.user_id == user_id))


def read_password() -> str:
    if not sys.stdin.isatty():
        # Support a single line piped from a secret manager, never a CLI argument.
        return sys.stdin.readline(MAX_PASSWORD_LENGTH + 2).rstrip("\r\n")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("New demo password (15–256 characters): ")
        if password != getpass.getpass("Confirm password: "):
            raise SystemExit("Passwords did not match.")
        return password


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("login", choices=sorted(ALL_ACCOUNTS))
    args = parser.parse_args()
    try:
        set_password(InitSettings(), args.login, read_password())
    except Exception:  # noqa: BLE001 - keep credentials and database details out of logs
        raise SystemExit(
            "Password setup failed. Check seed, input length and initialization."
        ) from None
    print("Demo password updated and existing sessions revoked.")
