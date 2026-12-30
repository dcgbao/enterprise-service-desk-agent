# Local equipment fixture

From the repository root, create `.env` from [the example](../../.env.example) if missing. Set distinct URL-safe passwords for the owner (`POSTGRES_PASSWORD`) and API (`RUNTIME_POSTGRES_PASSWORD`). Keep the original owner password for an existing volume.

```sh
docker compose --profile tools build
docker compose run --rm init
docker compose run --rm init python -m app.db.seed
docker compose up -d
curl --fail http://127.0.0.1:3000/api/health/ready
```

Use the configured web port if overridden. The initializer starts its database dependency, installs pgvector, upgrades Alembic and the checkpoint schema, and configures the runtime login. Rerun it after migration changes. The API only checks readiness.

To upgrade an existing `0001_storage` volume, rebuild and run the initializer with the existing passwords. Restart the API with the rebuilt image. Seeding is optional. Migration `0002_runtime_locks` preserves historical events and requires JSON objects for new audit details. If older events contain other JSON types, the database leaves `ck_event_audit_object` unvalidated for those rows. An owner can check for this without displaying any event data.

```sql
SELECT convalidated FROM pg_constraint
WHERE conrelid = 'ticket_events'::regclass AND conname = 'ck_event_audit_object';
```

The [seed module](../../backend/app/db/seed.py) ships in the API image so Compose and the [ECS init task](../../deploy/README.md#4-register-tasks-initialize-rds-and-start-services) use the same fixture. It inserts a Requester, their Direct Manager with the Approver role, a separate Support User, a headset catalog item and one available asset. Random passwords are hashed and discarded. Reruns preserve IDs, password hashes and any later allocations.

Run `uv run --locked --directory backend pytest` with Docker running to test an isolated PostgreSQL instance. Tests use temporary storage and do not use the Compose volume.
