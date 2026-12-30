"""Service desk persistence and history constraints."""

from pathlib import Path

from alembic import op

revision = "0001_storage"
down_revision = None


def upgrade() -> None:
    schema = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    op.get_bind().exec_driver_sql(schema)


def downgrade() -> None:
    op.execute("""
        DROP TABLE access_grants, equipment_allocations, ticket_events, approvals, revisions,
                   tickets, messages, intake_drafts, intake_turns, conversations, access_rules,
                   applications, sessions, user_roles, users, assets, equipment_items,
                   command_receipts, kb_chunks, kb_documents, daily_model_usage
    """)
    op.execute("DROP FUNCTION require_ticket_source(), protect_revision(), protect_approval()")
