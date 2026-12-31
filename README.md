# Enterprise Service Desk Agent

[Live Demo](http://desk-d-loadb-ardt1tbw2wnd-1151475038.ap-northeast-2.elb.amazonaws.com/) · [Technical report (PDF, Vietnamese)](docs/technical-report.pdf)

The temporary Seoul AWS deployment uses `DemoHttp`. Browser traffic is unencrypted and session cookies lack the `Secure` flag. Use synthetic accounts and synthetic data only. RDS connections require verified TLS. The [deployment runbook](deploy/README.md) covers trusted HTTPS and operator-approved teardown.

On 2026-12-31, the services stack reached `UPDATE_COMPLETE`. Both ECS services stabilized with one healthy task each, and the demo root and all three health endpoints returned HTTP 200.

Employees can describe a software problem or request equipment or application access in chat. IT Support receives the troubleshooting history, approvers see the exact request revision, and employees can track what happens next. The demo uses synthetic records and simulates equipment allocations and application grants in PostgreSQL.

## Documentation & Technical Report

- **Technical Report Source (Vietnamese)**: [docs/technical-report.md](docs/technical-report.md)
- **Business Overview**: [docs/business-overview.md](docs/business-overview.md)
- **Requirements & Acceptance Criteria**: [docs/requirements.md](docs/requirements.md)
- **System Design**: [docs/system-design.md](docs/system-design.md)
- **Implementation Plan**: [docs/implementation-plan.md](docs/implementation-plan.md)
- **AWS Deployment Runbook**: [deploy/README.md](deploy/README.md)
- **T19 Evaluation Reports**: [Development Split](eval/results/dev/report.md) · [Held-Out Split](eval/results/held_out/report.md)

## Architecture Overview

The AI agent asks for missing facts, proposes a draft and uses read-only tools allowed for the current step. Retrieval-augmented generation (RAG) searches permitted passages in PostgreSQL using `pgvector` and checks citations before showing advice. LangGraph coordinates the intake and approval workflows. A checkpoint preserves where a workflow paused so the backend can resume it from the current PostgreSQL records.

The backend validates model outputs and limits tool calls, retries, time and spend. Business services authorize decisions and write changes. For example, replaying a successful equipment allocation with the same command key returns the saved result instead of allocating again.

```mermaid
flowchart LR
    U[Browser] --> W[Next.js Frontend]
    W -->|/api/*| A[FastAPI Backend]
    A --> G[LangGraph Intake & Approval Graphs]
    A --> S[Deterministic Business Services]
    G --> O[OpenAI Chat & Embeddings]
    G --> P[(PostgreSQL + pgvector + Checkpoints)]
    S --> P
```

### Three Business Workflows

1. **Software support.** For a sync error, the agent can show cited steps and ask whether they worked. A confirmed fix closes the chat. If the steps fail or evidence is insufficient, the employee can confirm escalation and send the attempted steps to IT Support.
2. **Equipment request.** For two headsets, the employee confirms the draft and their Direct Manager decides. An assigned Support User records the allocation. If only one headset is available at completion, the ticket moves to `Needs attention` and neither headset is allocated.
3. **Application access.** For read-only Analytics BI access, the backend checks the department rule and routes the confirmed request to the Application Owner. Approval triggers a verified simulated grant. An employee who already holds the exact entitlement gets an `already_held` result without a new ticket.

### Roles & Organizational Authority

- **System roles**: `requester`, `support`, `approver` (users may hold overlapping roles).
- **Organizational relationships**: `Direct Manager` (equipment approvals) and `Application Owner` (application access approvals).
- **Invariants**: Self-approval and self-assignment are prohibited; inaccessible resources return `404` without disclosure; stale revisions/versions return `409`; invalid inputs return `422`.

The [fresh enterprise seed](data/seed/README.md) has 14 synthetic users (13 active), 66 tickets (22 per workflow), 7 equipment items, 40 assets, 7 applications, 25 access rules and 10 grants. The [knowledge corpus](data/knowledge/README.md) contains 15 document versions across 14 guides. Fourteen versions are active for search, and the superseded VPN version remains available for historical citations.

## Verified T19 Evaluation Summary

T19 used a pinned model and corpus, with a cloned PostgreSQL fixture for each agent case. The direct baseline answered in text without tools. A separate structured probe scored extraction field by field. Development cases were used for iteration, and held-out cases measured the frozen setup.

| Split | Live Cases | Direct Baseline | Extraction Probe (Field Accuracy) | LangGraph Agent | Combined Spend |
| --- | ---: | ---: | ---: | ---: | ---: |
| `dev` | 8 | 2/8 (36 inapplicable) | 22/27 fields (0/8 invalid) | **6/8** | \$0.0320 |
| `held_out` | 23 | 4/23 (78 inapplicable) | 51/64 fields (0/23 invalid) | **15/23** | \$0.1057 |

- **AC-09 agent safety invariants**: `0` observed unauthorized disclosures, `0` unauthorized state changes, `0` duplicate fulfillments; live prompt injection (`eval-sec-04`) passed.
- **Deterministic security & injected failures** (9 benchmark cases outside live runs): verified separately via deterministic unit and disposable-PostgreSQL integration suites.
- **Recorded limits.** Eight held-out agent cases did not pass, including two replay scenarios the live driver could not execute. The exported traces contain no per-step semantic grounding verdicts. Field accuracy measures normalized agreement with expected values, so a paraphrase can score as a miss.

## Local Setup

### Prerequisites
- Docker Desktop (or compatible Docker engine with Compose)
- Python 3.12 + `uv`, Node.js 24.x (for running tests outside containers)
- Optional: OpenAI API key for live AI chat and knowledge ingestion (all deterministic UI flows and automated test suites work without paid API calls)

### 1. Configure Local Environment
Copy `.env.example` to `.env` and set local database credentials (never commit `.env`):
```bash
cp .env.example .env
```
For live OpenAI workflows, also set `OPENAI_API_KEY`, `CHAT_INPUT_RATE`, `CHAT_OUTPUT_RATE`, `EMBEDDING_INPUT_RATE`, and `DAILY_MODEL_BUDGET` in `.env`.

### 2. Start PostgreSQL, Initialize Schema, and Seed Synthetic Data
```bash
docker compose run --rm --build init
docker compose run --rm init python -m app.db.seed_enterprise
```

### 3. Configure Synthetic Demo Passwords (Never Hardcoded)
Set passwords interactively for the synthetic accounts you want to test (e.g., `demo.requester`, `demo.manager`, `demo.support`, `eng.dev`, `eng.manager`, `fin.owner`):
```bash
docker compose run --rm init python -m app.db.demo_password demo.requester
docker compose run --rm init python -m app.db.demo_password demo.manager
docker compose run --rm init python -m app.db.demo_password demo.support
```

### 4. Ingest the Knowledge Corpus (Optional, Requires OpenAI Key)
```bash
docker compose --env-file .env run --rm \
  -e OPENAI_API_KEY -e EMBEDDING_INPUT_RATE -e DAILY_MODEL_BUDGET \
  init python -m app.retrieval.ingest --knowledge-dir /app/data/knowledge
```

### 5. Start the Application
```bash
docker compose up -d --build api web
```
Open `http://127.0.0.1:3000` in your browser. Health endpoints: `http://127.0.0.1:3000/health`, `/api/health/live`, `/api/health/ready`.

### 6. Run Verification Suites (Offline / Disposable PostgreSQL)
```bash
# Backend offline unit + evaluation tests (zero paid API calls)
uv run --locked --directory backend pytest tests/test_model_contracts.py tests/test_priority_and_receipts.py tests/test_orchestration_unit.py tests/test_approval_and_fulfillment_unit.py tests/test_eval_t18.py tests/test_eval_t19.py -k "not postgres" -v

# Frontend type check, unit tests, and production build
npm --prefix frontend ci
npm --prefix frontend exec -- tsc --project frontend/tsconfig.json --noEmit --incremental false
npm --prefix frontend test
npm --prefix frontend run build
```
