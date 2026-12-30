"""Atomic, concurrency-safe synthetic equipment asset allocation."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.db.models import Asset, EquipmentAllocation, Revision, Ticket


@dataclass(frozen=True)
class AllocationResult:
    allocated: bool
    asset_ids: tuple[UUID, ...]
    available_count: int
    reason: str | None = None


def allocate_equipment(
    db: Session,
    *,
    ticket: Ticket,
    revision: Revision,
    allocated_at: datetime,
) -> AllocationResult:
    """Atomically allocate the full approved quantity or allocate nothing.

    Locks candidate unallocated assets in ascending ID order, rechecks availability
    in a fresh READ COMMITTED statement to handle concurrent commits cleanly, and
    inserts all required allocations only when the entire quantity is available.
    """
    if revision.item_id is None or revision.quantity is None or not 1 <= revision.quantity <= 5:
        return AllocationResult(
            allocated=False,
            asset_ids=(),
            available_count=0,
            reason="invalid_revision",
        )

    prior = list(
        db.scalars(
            select(EquipmentAllocation.asset_id).where(
                EquipmentAllocation.ticket_id == ticket.id,
                EquipmentAllocation.rev == revision.rev,
            )
        )
    )
    if prior:
        return AllocationResult(
            allocated=False,
            asset_ids=(),
            available_count=0,
            reason="existing_allocation_conflict",
        )

    already_allocated = exists(
        select(EquipmentAllocation.asset_id).where(EquipmentAllocation.asset_id == Asset.id)
    )
    locked_ids = list(
        db.scalars(
            select(Asset.id)
            .where(Asset.item_id == revision.item_id, ~already_allocated)
            .order_by(Asset.id.asc())
            .with_for_update()
        )
    )
    if len(locked_ids) < revision.quantity:
        return AllocationResult(
            allocated=False,
            asset_ids=(),
            available_count=len(locked_ids),
            reason="insufficient_inventory",
        )

    # Fresh READ COMMITTED statement rechecks allocations committed while waiting on locks.
    available_ids = list(
        db.scalars(
            select(Asset.id)
            .where(Asset.id.in_(locked_ids), ~already_allocated)
            .order_by(Asset.id.asc())
        )
    )
    if len(available_ids) < revision.quantity:
        return AllocationResult(
            allocated=False,
            asset_ids=(),
            available_count=len(available_ids),
            reason="insufficient_inventory",
        )

    chosen = available_ids[: revision.quantity]
    for asset_id in chosen:
        db.add(
            EquipmentAllocation(
                asset_id=asset_id,
                item_id=revision.item_id,
                requester_id=ticket.requester_id,
                ticket_id=ticket.id,
                rev=revision.rev,
                allocated_at=allocated_at,
            )
        )
    db.flush()

    verified = list(
        db.scalars(
            select(EquipmentAllocation.asset_id)
            .where(
                EquipmentAllocation.ticket_id == ticket.id,
                EquipmentAllocation.rev == revision.rev,
                EquipmentAllocation.item_id == revision.item_id,
                EquipmentAllocation.requester_id == ticket.requester_id,
            )
            .order_by(EquipmentAllocation.asset_id.asc())
        )
    )
    if len(verified) != revision.quantity:
        raise RuntimeError("Equipment allocation verification count mismatch")

    return AllocationResult(
        allocated=True,
        asset_ids=tuple(verified),
        available_count=len(available_ids),
        reason=None,
    )
