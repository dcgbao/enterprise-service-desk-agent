"""Explicit, insert-only synthetic equipment fixture."""

import secrets
from uuid import UUID

from argon2 import PasswordHasher
from sqlalchemy.dialects.postgresql import insert

from app.db.initialize import InitSettings, owner_engine
from app.db.models import Asset, EquipmentItem, User, UserRole

MANAGER = UUID("d180701c-4652-4fc6-a960-8afb36a7786e")
REQUESTER = UUID("82f84696-aa14-4695-b401-ce7860c1df44")
SUPPORT = UUID("88946545-920d-443d-9758-22f8ea7ab3ca")
HEADSET = UUID("7db0bf96-7a10-4c2d-9a46-96c9f8982771")
ASSET = UUID("246265cb-d847-47c3-9356-39b8b4cd682b")


def seed(settings: InitSettings) -> None:
    hasher = PasswordHasher()
    with owner_engine(settings) as engine, engine.begin() as connection:
        for user_id, login, display, department, manager_id, role in (
            (MANAGER, "demo.manager", "Demo Manager", "Operations", None, "approver"),
            (REQUESTER, "demo.requester", "Demo Requester", "Operations", MANAGER, "requester"),
            (SUPPORT, "demo.support", "Demo Support", "IT", None, "support"),
        ):
            # These fixtures have no recoverable sign-in credentials.
            connection.execute(
                insert(User)
                .values(
                    id=user_id,
                    login=login,
                    display_name=display,
                    department=department,
                    active=True,
                    manager_id=manager_id,
                    password_hash=hasher.hash(secrets.token_bytes(32)),
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            connection.execute(
                insert(UserRole).values(user_id=user_id, role=role).on_conflict_do_nothing()
            )
        connection.execute(
            insert(EquipmentItem)
            .values(id=HEADSET, normalized_name="headset", active=True)
            .on_conflict_do_nothing(index_elements=["id"])
        )
        connection.execute(
            insert(Asset)
            .values(id=ASSET, asset_tag="DEMO-HEADSET-001", item_id=HEADSET)
            .on_conflict_do_nothing(index_elements=["id"])
        )


if __name__ == "__main__":
    try:
        seed(InitSettings())
    except Exception as error:  # noqa: BLE001 - never send driver details to task logs
        raise SystemExit(
            f"Equipment seed failed ({type(error).__name__}). Check initialization and fixture conflicts."
        ) from None
    print("Equipment fixture ready.")
