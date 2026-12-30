"""Allow runtime row locks without granting the ability to change reference data."""

from alembic import op

revision = "0002_runtime_locks"
down_revision = "0001_storage"

REFERENCE_TABLES = (
    "users",
    "user_roles",
    "applications",
    "access_rules",
    "equipment_items",
    "assets",
)


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION prevent_runtime_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF current_user = 'desk_runtime' THEN
                RAISE EXCEPTION 'Runtime updates to % are prohibited', TG_TABLE_NAME
                    USING ERRCODE = '42501';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    for table in REFERENCE_TABLES:
        op.execute(f"""
            CREATE TRIGGER protect_reference_data BEFORE UPDATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION prevent_runtime_update()
        """)

    # Never rewrite historical audit events. Enforce the shape on every new write,
    # even if the previous schema admitted non-object JSON in an existing volume.
    op.create_check_constraint(
        "ck_event_audit_object",
        "ticket_events",
        "jsonb_typeof(audit_details) = 'object'",
        postgresql_not_valid=True,
    )
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT FROM ticket_events WHERE jsonb_typeof(audit_details) <> 'object'
            ) THEN
                ALTER TABLE ticket_events VALIDATE CONSTRAINT ck_event_audit_object;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    # Never remove the guard while the runtime login still has locking privileges.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'desk_runtime') THEN
                REVOKE UPDATE (id) ON users, applications, equipment_items, assets FROM desk_runtime;
                REVOKE UPDATE (user_id) ON user_roles FROM desk_runtime;
                REVOKE UPDATE (app_id) ON access_rules FROM desk_runtime;
                REVOKE SELECT ON ticket_events FROM desk_runtime;
                GRANT SELECT (id, ticket_id, rev, actor_id, action, from_status, to_status,
                              public_note, correlation_id, occurred_at) ON ticket_events TO desk_runtime;
            END IF;
        END;
        $$
    """)
    for table in REFERENCE_TABLES:
        op.execute(f"DROP TRIGGER protect_reference_data ON {table}")
    op.execute("DROP FUNCTION prevent_runtime_update()")
    op.drop_constraint("ck_event_audit_object", "ticket_events", type_="check")
