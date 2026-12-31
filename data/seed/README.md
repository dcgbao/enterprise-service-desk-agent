# Synthetic Seed Fixtures

From the repository root, create `.env` from [the example](../../.env.example) if missing. Set distinct URL-safe passwords for the owner (`POSTGRES_PASSWORD`) and API (`RUNTIME_POSTGRES_PASSWORD`). Keep the original owner password when reusing an existing volume.

## Minimal Equipment Fixture (T03)

```sh
docker compose --profile tools build
docker compose run --rm init
docker compose run --rm init python -m app.db.seed
docker compose up -d
curl --fail http://127.0.0.1:3000/api/health/ready
```

Use the configured web port if overridden. The initializer starts its database dependency, installs `pgvector`, upgrades Alembic and the checkpoint schema, and configures the runtime login. Rerun it after migration changes. The API only checks readiness.

The [minimal seed module](../../backend/app/db/seed.py) inserts `demo.requester`, their Direct Manager `demo.manager` (`approver`), `demo.support` (`support`), the `headset` catalog item, and one available asset (`DEMO-HEADSET-001`).

## Complete Synthetic Enterprise Dataset (T11)

To load the full deterministic enterprise dataset safely and repeatably on top of the initialized schema (preserving existing T03 accounts, configured password hashes, user-created tickets/conversations, and any prior asset allocations):

```sh
docker compose --profile tools build
docker compose run --rm init
docker compose run --rm init python -m app.db.seed_enterprise
docker compose run --rm init python -m app.db.validate_seed
```

To validate the versioned knowledge-base corpus in [data/knowledge](../knowledge/README.md) from the host:

```sh
uv run --locked --directory backend python -m app.db.validate_seed --skip-db --knowledge-dir ../data/knowledge
```

### Enterprise Dataset Summary

- **14 synthetic users** (13 active, 1 inactive). There are three system roles and 19 role assignments across the users. Active accounts include 11 Requesters, 4 Approvers and 3 Support Users. These counts overlap. Direct Manager and Application Owner are relationships. The seed includes a non-approver application owner to exercise blocked routing.
- **7 equipment catalog items** (6 active, 1 inactive) and **40 assets**. Fifteen assets have allocation records and 25 are unallocated, including one asset for the inactive legacy projector. The active webcam item has no unallocated stock.
- **7 applications** (5 active with eligible `approver` owners, 1 active with a non-approver owner `Campaign Studio`, 1 inactive `Legacy Directory`), **25 department-based `read_only`/`edit` access rules**, and **10 unique access grants**.
- **66 deterministic tickets** (22 software, 22 equipment, 22 application access) covering all nine lifecycle statuses, P1–P4 priorities, multi-revision invalidated approvals, timeline events, consumed historical decisions, and recoverable pending approvals.
- **15 document versions** in [data/knowledge](../knowledge/README.md), with 14 active versions and one superseded VPN version. The database seed and corpus ingestion are separate commands.

### Setting Demo Account Passwords

Seeded accounts receive discarded random password hashes. Configure or rotate sign-in passwords interactively for any active seeded account (see [backend/AUTHENTICATION.md](../../backend/AUTHENTICATION.md)):

```sh
docker compose run --rm init python -m app.db.demo_password demo.requester
docker compose run --rm init python -m app.db.demo_password demo.manager
docker compose run --rm init python -m app.db.demo_password demo.support
```

Additional active T11 logins supported by `app.db.demo_password`: `ops.specialist`, `eng.manager`, `eng.dev`, `eng.qa`, `fin.owner`, `fin.analyst`, `it.lead`, `support.analyst`, `mkt.coordinator`, and `mkt.analyst`.

## Migration Upgrade Note

To upgrade an existing `0001_storage` volume, rebuild and run the initializer with the existing passwords. Restart the API with the rebuilt image. Migration `0002_runtime_locks` preserves historical events and requires JSON objects for new audit details. An owner can check validation status without displaying event data:

```sql
SELECT convalidated FROM pg_constraint
WHERE conrelid = 'ticket_events'::regclass AND conname = 'ck_event_audit_object';
```

Run `uv run --locked --directory backend pytest` with Docker running to test against isolated disposable PostgreSQL instances without touching the Compose volume.
