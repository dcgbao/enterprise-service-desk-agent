"""Server-side sessions. Only a SHA-256 digest of the cookie reaches PostgreSQL."""

import secrets
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256

from sqlalchemy import Engine, delete, func, insert, or_, select

from app.db.models import Session, User, UserRole
from app.services.authorization import Actor, Role
from app.services.credentials import verify_password

LIFETIME = timedelta(hours=8)


@dataclass(frozen=True)
class Identity:
    actor: Actor
    csrf_token: str = field(repr=False)


def digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def login(
    engine: Engine, name: str, password: str, previous: str | None
) -> tuple[str, Identity] | None:
    # Hashing runs outside database transactions and connection checkout.
    with engine.connect() as db:
        credential = db.execute(
            select(User.id, User.password_hash).where(User.login == name, User.active)
        ).one_or_none()
    verified = verify_password(credential.password_hash if credential else None, password)
    if not verified or credential is None:
        return None

    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    with engine.begin() as db:
        # Serialize session issuance with password resets and account deactivation.
        user = db.execute(
            select(User.id, User.display_name)
            .where(
                User.id == credential.id,
                User.login == name,
                User.active,
                User.password_hash == credential.password_hash,
            )
            .with_for_update(read=True)
        ).one_or_none()
        if not user:
            return None
        roles = db.scalars(select(UserRole.role).where(UserRole.user_id == user.id))
        actor = Actor(user.id, user.display_name, frozenset(map(Role, roles)))
        cleanup = Session.expires_at <= func.now()
        if previous:
            cleanup = or_(cleanup, Session.token_digest == digest(previous))
        db.execute(delete(Session).where(cleanup))
        db.execute(
            insert(Session).values(
                token_digest=digest(token),
                user_id=user.id,
                csrf_secret=csrf,
                expires_at=func.now() + LIFETIME,
            )
        )
    return token, Identity(actor, csrf)


def resolve(engine: Engine, token: str) -> Identity | None:
    key = digest(token)
    with engine.begin() as db:
        rows = db.execute(
            select(
                User.id,
                User.display_name,
                UserRole.role,
                Session.csrf_secret,
                User.active,
                (Session.expires_at > func.now()).label("unexpired"),
            )
            .select_from(Session)
            .join(User, User.id == Session.user_id)
            .outerjoin(UserRole, UserRole.user_id == User.id)
            .where(Session.token_digest == key)
        ).all()
        if not rows:
            return None
        if not rows[0].active or not rows[0].unexpired:
            # An observed disabled account cannot regain this session on reactivation.
            db.execute(delete(Session).where(Session.token_digest == key))
            return None
        roles = frozenset(Role(row.role) for row in rows if row.role is not None)
        return Identity(Actor(rows[0].id, rows[0].display_name, roles), rows[0].csrf_secret)


def revoke(engine: Engine, token: str) -> None:
    with engine.begin() as db:
        db.execute(delete(Session).where(Session.token_digest == digest(token)))
