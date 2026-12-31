"""One committed reservation per provider dispatch. No database connection during I/O."""

from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from threading import Lock
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import ModelSettings
from app.db.models import Conversation, DailyModelUsage, IntakeTurn, User, UserRole
from app.services.authorization import Actor, Inaccessible, Role, owned_conversations


@dataclass(frozen=True)
class Turn:
    actor: Actor
    conversation_id: UUID
    turn_id: UUID
    correlation_id: UUID = field(default_factory=uuid4)


class Blocked(Exception):
    """Fixed internal reason codes only."""


@dataclass(frozen=True)
class Rates:
    input: Decimal
    output: Decimal

    def cost(self, inputs: int, outputs: int) -> Decimal:
        amount = (inputs * self.input + outputs * self.output) / 1_000_000
        return amount.quantize(Decimal("0.0000000001"), rounding=ROUND_CEILING)


@dataclass(frozen=True)
class Reservation:
    day: date
    amount: Decimal
    rates: Rates
    deadline: float
    attempt: int
    retries: int
    department: str = field(repr=False)


class UserThrottle:
    def __init__(self):
        self.lock = Lock()
        self.window = deque()

    def admit(self, user_id: UUID, limit: int):
        with self.lock:
            now = monotonic()
            while self.window and self.window[0][0] <= now:
                self.window.popleft()
            if sum(uid == user_id for _, uid in self.window) >= limit:
                raise Blocked("throttled")
            self.window.append((now + 60, user_id))


# The single API process shares this window across sessions, conversations and adapters.
_THROTTLE = UserThrottle()


def bound_statement(db: Connection, deadline: float) -> None:
    # PostgreSQL interprets zero as no timeout. Never round an expired budget up.
    remaining_ms = int(min(3.0, deadline - monotonic()) * 1000)
    if remaining_ms < 1:
        raise Blocked("deadline")
    db.exec_driver_sql(f"SET LOCAL statement_timeout = {remaining_ms}")


def _reserve_spend(db, settings, amount, deadline):
    if settings.daily_model_budget is None:
        raise Blocked("pricing_unavailable")
    day = datetime.now(UTC).date()
    bound_statement(db.connection(), deadline)
    db.execute(insert(DailyModelUsage).values(usage_date=day).on_conflict_do_nothing())
    bound_statement(db.connection(), deadline)
    usage = db.get(DailyModelUsage, day, with_for_update=True)
    if usage.spent + usage.reserved + amount > settings.daily_model_budget:
        raise Blocked("spend_limit")
    usage.reserved += amount
    return day


def reserve_ingestion(engine: Engine, settings: ModelSettings, *, retry: int, deadline: float):
    """Reserve a batch against the same project ledger, independently of interactive turns."""
    if settings.embedding_input_rate is None:
        raise Blocked("pricing_unavailable")
    rates = Rates(settings.embedding_input_rate, Decimal(0))
    # Batch preflight uses the embedding tokenizer against this reservation ceiling.
    amount = rates.cost(settings.model_input_tokens, 0)
    with Session(engine) as db, db.begin():
        day = _reserve_spend(db, settings, amount, deadline)
        return Reservation(day, amount, rates, deadline, retry + 1, retry, "")


def reserve_direct_chat(engine: Engine, settings: ModelSettings, *, deadline: float) -> Reservation:
    """Reserve worst-case chat spend against the shared daily ledger for direct evaluation calls."""
    if (
        settings.chat_input_rate is None
        or settings.chat_output_rate is None
        or settings.daily_model_budget is None
    ):
        raise Blocked("pricing_unavailable")
    rates = Rates(settings.chat_input_rate, settings.chat_output_rate)
    amount = rates.cost(settings.model_input_tokens, settings.chat_output_tokens)
    with Session(engine) as db, db.begin():
        day = _reserve_spend(db, settings, amount, deadline)
        return Reservation(day, amount, rates, deadline, 1, 0, "")


def reserve(
    engine: Engine,
    settings: ModelSettings,
    context: Turn,
    *,
    embedding: bool,
    retry: bool,
    deadline: float,
) -> Reservation:
    input_rate = settings.embedding_input_rate if embedding else settings.chat_input_rate
    output_rate = Decimal(0) if embedding else settings.chat_output_rate
    if input_rate is None or output_rate is None or settings.daily_model_budget is None:
        raise Blocked("pricing_unavailable")
    rates = Rates(input_rate, output_rate)
    amount = rates.cost(settings.model_input_tokens, settings.chat_output_tokens)
    actor = context.actor
    with Session(engine) as db, db.begin():
        bound_statement(db.connection(), deadline)
        row = db.execute(
            owned_conversations(actor)
            .select_from(Conversation)
            .join(IntakeTurn, IntakeTurn.conversation_id == Conversation.id)
            .join(User, User.id == Conversation.requester_id)
            .join(UserRole, UserRole.user_id == User.id)
            .with_only_columns(IntakeTurn, User.department)
            .where(
                IntakeTurn.conversation_id == context.conversation_id,
                IntakeTurn.turn_id == context.turn_id,
                User.active,
                UserRole.role == Role.REQUESTER,
            )
            .with_for_update(of=IntakeTurn)
        ).one_or_none()
        if row is None:
            raise Inaccessible
        turn, department = row
        if turn.outcome is not None:
            raise Blocked("turn_closed")
        if turn.provider_attempts >= settings.provider_attempts:
            raise Blocked("attempt_limit")
        if retry and turn.retries_used >= settings.provider_retries:
            raise Blocked("retry_limit")

        now = datetime.now(UTC)
        # Clamp once, never extend an existing deadline on re-entry or recovery.
        turn.deadline_at = min(turn.deadline_at, now + timedelta(seconds=deadline - monotonic()))
        deadline = min(deadline, monotonic() + (turn.deadline_at - now).total_seconds())
        bound_statement(db.connection(), deadline)
        day = _reserve_spend(db, settings, amount, deadline)
        bound_statement(db.connection(), deadline)
        _THROTTLE.admit(actor.user_id, settings.user_attempts_per_minute)
        turn.provider_attempts += 1
        turn.retries_used += int(retry)
        return Reservation(
            day, amount, rates, deadline, turn.provider_attempts, turn.retries_used, department
        )


def settle(engine: Engine, reservation: Reservation, cost: Decimal):
    with engine.begin() as db:
        # A proven non-dispatch must be released even when the caller timed out.
        if cost == 0 and reservation.deadline <= monotonic() + 0.001:
            db.exec_driver_sql("SET LOCAL statement_timeout = 1000")
        else:
            bound_statement(db, reservation.deadline)
        db.execute(
            update(DailyModelUsage)
            .where(DailyModelUsage.usage_date == reservation.day)
            .values(
                reserved=DailyModelUsage.reserved - reservation.amount,
                spent=DailyModelUsage.spent + cost,
            )
        )
