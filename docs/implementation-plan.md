# Enterprise Service Desk Agent — MVP implementation plan

Build the [equipment request](business-overview.md#equipment-request) first. A Requester confirms one item, the eligible Direct Manager acts as Approver, and a different User assigned to the ticket acts as Support User. Verify the persisted allocation and ticket history after an API restart. This path exercises the core authorization and recovery rules before the full range of cases.

All tasks and verification steps describe planned work. T01–T20 are required for MVP release (P0). T21 is an optional enhancement (P1). Task priorities are independent of ticket priorities. Use disposable PostgreSQL with pgvector for persistence and concurrency tests.

## Delivery sequence

| Work group | Outcome | Reference |
| --- | --- | --- |
| [T01–T04](#foundations-and-early-deployment-preparation) | Local services, storage and early AWS smoke test | [Deployment design](system-design.md#7-local-development-and-aws) |
| [T05–T10](#thin-vertical-slice) | One complete equipment request with authenticated usage limits | [Authorization](system-design.md#users-roles-and-authorization) and [approval recovery](system-design.md#approval-workflow-and-restart-recovery) |
| [T11–T17](#retrieval-and-remaining-workflows) | Synthetic data, tools, remaining workflows and recovery paths | [Model and retrieval design](system-design.md#4-model-and-retrieval-configuration) and [permitted transitions](system-design.md#allowed-ticket-transitions) |
| [T18–T21](#evaluation-and-release) | Evaluation, release evidence and optional follow-up | [Acceptance criteria](requirements.md#9-acceptance-criteria) and [scoring](system-design.md#evaluation-and-sign-off) |

## Implementation groups and critical path

- **Equipment workflow.** T01 → T03 → T05 → T06 → T07 → T09 → T10. T06 tests confirmation from database fixtures before graph integration. T08 model adapter work can start after T01. T08 requires T03 and T05 to complete authenticated usage throttling and database-backed spending reservations. Complete T08 before T09.
- **Deployment.** Start T02 alongside T03. Run T04 once both are ready. Early smoke testing and final release verification are separate P0 gates. Local work and mocked checks can proceed while cloud access is pending.
- **Remaining workflows.** T03 → T11 → T12 → T13 prepares shared data and tools. T12 also needs T08, and T13 needs T05. T14 and T15 both require T09 and T13. T15 also depends directly on T11. They join T10 at T16.
- **Release.** T18 depends on T08 and T11. T16 → T17 → T19 → T20 completes the main path. T19 requires T16, T17 and T18. T20 requires T04 and T19. Record evidence for live compatibility probes, held-out evaluation and the deployed demonstration.

Check [external prerequisites](#assumptions-and-unresolved-prerequisites) early. Each task below lists its direct dependencies, expected modules and verification criteria.

## Task details

### Foundations and early deployment preparation

#### T01 · P0 · Bootstrap locally

**Dependencies** None

**Files and modules** backend/pyproject.toml, frontend/package.json, lockfiles, Dockerfiles, compose.yaml, app configuration

Pin dependencies and linux/amd64 across Mac Compose and Linux X86_64 Fargate images. Package Next.js standalone with static assets. Web, API and database start locally. Implement lightweight health handlers and same-origin /api routing. If required configuration is missing, startup must fail with a safe diagnostic.

**Verify** — Build with `docker compose build`, start services and probe `/health` and `/api/health/live` through the web origin.

#### T02 · P0 · Prepare AWS deployment

**Depends on** T01

**Files and modules** deploy/, runtime settings, deployment runbook

Record region, permissions, subnets, DNS, certificate, database engine and secret references. Define ECR, Fargate, ALB paths and target groups, private RDS, execution roles and CloudWatch retention using the existing design. Name a blocking prerequisite and owner for each unavailable value.

**Verify** — Review configuration against design §7. Check platform, sizing, ports, security groups, secret access, RDS CA bundle and separate initialization credentials.

#### T03 · P0 · Establish storage

**Depends on** T01

**Files and modules** backend/migrations/, app/db/, data/seed, integration fixtures

Use a dedicated initialization task for pgvector, migrations, private PostgresSaver setup and grants. Include versioned drafts, message order, composite FKs, receipts, item catalog and usage counters. At startup the application checks database readiness only. It uses runtime privileges. Seed a minimal equipment scenario with a Requester, their eligible Direct Manager holding the Approver role, a separate eligible Support User and an available asset. Migrations run on an empty DB and repeated seeding preserves keys.

**Verify** — Test invalid composite FKs and duplicate assets. Round-trip a minimal checkpoint across saver connections. Full approval interrupts belong to T09.

#### T04 · P0 · Smoke-test containers behind the ALB

**Depends on** T02, T03

**Files and modules** deploy/, health handlers, deployment runbook

Deploy initial images by digest and initialize the demo RDS database. Check target health, application and saver RDS certificate and hostname validation, logs, replacement and startup resource use. Use trusted HTTPS when ready, otherwise enable only the exact HTTP health routes in design §7. Record image digests and results before final release.

**Verify** — Probe /health and /api/health/ready through the ALB. Check HTTP blocks all application traffic in health-only mode or redirects in HTTPS mode. Replace a task and repeat.

### Thin vertical slice

#### T05 · P0 · Establish identity and resource checks

**Depends on** T03

**Files and modules** app/api/auth, app/services/authorization, app/db/sessions

Verify account activity on every authenticated request, the exact origin on browser writes and session-bound CSRF on authenticated writes. Check Requester, Support User and Approver roles, including overlapping roles. Scope queues and actions by ownership, the assigned User, current organizational authority, approval ID, revision, ticket version and business state as applicable.

**Verify** — API tests for login/logout, disabled account, wrong origin or token, foreign ticket, an unassigned Support User, self-approval and self-fulfillment.

#### T06 · P0 · Confirm one versioned draft

**Depends on** T05

**Files and modules** app/services/intake, priority and receipts, app/api/tickets

Persist versioned previews. `POST /api/tickets` calls `confirm_and_create` directly. Validate draft ownership, explicit confirmation, the latest ready draft version, active catalog item and quantity 1–5. Resolve the eligible Direct Manager with the Approver role and atomically store P1–P4 targets, revision, pending approval, submitted draft, event and response snapshot with the caller key.

**Verify** — Use database draft fixtures without a graph or model. Test priority boundaries, stale drafts, invalid quantities and concurrent retries. Assert one ticket, one approval and identical authorized replay.

#### T07 · P0 · Approve and allocate equipment

**Depends on** T06

**Files and modules** app/services/approvals, fulfillment, inventory, app/api/approvals and support actions

Verify that the assigned User still holds the Approver role and is the Requester’s Direct Manager. Recheck the request revision. Deny self-approval and stale decisions. On approval, commit the handoff to a Support User and the response under the caller’s idempotency key. The assigned Support User must differ from the Requester. Only the assigned Support User can allocate the entire quantity and complete the ticket atomically.

**Verify** — Service tests for preapproval denial, wrong Approver, one approved allocation, insufficient stock, replay and two tickets competing for one asset.

#### T08 · P0 · Implement structured intake

**Depends on** T01, T03, T05

**Files and modules** app/config.py, app/ai/contracts and prompts, model adapter

Configure ChatOpenAI and OpenAIEmbeddings centrally. Parse enum-based intake with nullable fields, reported impact, urgency, priority evidence and missing fields. Separate strict structured-output nodes from native tool calls. Validate locally. Limit chat output to 1,200 tokens per call. Enforce 12 provider attempts and at most one retry within 45 seconds per turn. Start model adapter development after T01. Use T05 authenticated identity for per-user throttling and the T03 database counters for project spend reservations.

**Verify** — Mock extraction, missing evidence, malformed output and timeout. Verify authenticated per-user throttling and test spending reservation exhaustion against the database. Run a separate real-account compatibility probe for strict schema, native bind_tools call and embedding dimension with exact pinned models and packages.

#### T09 · P0 · Separate intake and durable approval

**Depends on** T03, T07, T08

**Files and modules** app/ai/intake and approval graphs, app/api/conversations, app/services/recovery

Persist previews and ordered responses. Run synchronous graphs and PostgresSaver with bounded slots and dedicated nonblocking locks. Initialize by approval ID from committed state. Resume only a matching authorized wait. End the equipment approval workflow at the handoff to the assigned Support User.

**Verify** — Restart before first checkpoint, at an interrupt and after decision commit. Assert receipt replay even on handoff failure, one manual allocation, no supplied thread/state and lock cleanup on exception.

#### T10 · P0 · Demonstrate the equipment slice

**Depends on** T09

**Files and modules** frontend/app/, frontend/components/, browser tests

Provide sign-in, Requester confirmation and a ticket timeline. Let the assigned Approver review the revision as the Requester’s Direct Manager. Let the assigned Support User fulfill the request. Show the Requester’s allocated asset from persisted records.

**Verify** — In three browser sessions with an API restart, submit, approve, fulfill and reload. Confirm AC-03 and that each actor sees only their permitted view.

### Retrieval and remaining workflows

#### T11 · P0 · Complete synthetic data

**Depends on** T03

**Files and modules** data/seed, data/knowledge, fixture validator

Seed at least 6 synthetic users, at least 60 synthetic tickets and at least 12 versioned synthetic knowledge documents. Include overlapping roles, all three categories, allowed and denied access levels, allocated and available assets, existing grants and consistent history. Mark finished seed decisions consumed and keep pending instances recoverable without chat.

**Verify** — Run the seed twice. Assert minimum counts, unique entitlements, valid authority relationships and consistent fulfillment records.

#### T12 · P0 · Ingest and cite the corpus

**Depends on** T08, T11

**Files and modules** app/retrieval/, ingestion command, retrieval tests

Chunk by section, embed with the configured dimensions, publish versions atomically and retrieve permitted passages. Keep stable citations across re-ingestion.

**Verify** — Ingest twice with test embeddings, query a known symptom and resolve a historical citation. Test audience access, stable anchors, normalized spans and rejection of fabricated references.

#### T13 · P0 · Dispatch model-proposed tools

**Depends on** T05, T12

**Files and modules** app/ai/tools, app/services/resource lookup, retrieval handlers

Bind search_policy, lookup_resources, find_related_tickets and draft_action_plan in native tool nodes by phase, separate from structured output. Validate real tool-call arguments and return results by call ID. Scope all reads. Plans are advisory and deterministic related-ticket matches are suggestions.

**Verify** — Test each schema, an unknown tool, foreign resource lookup, repeated query, malformed arguments and a proposed write. Run a live smoke test of strict tool schemas and call-ID dispatch with pinned packages.

#### T14 · P0 · Complete software support

**Depends on** T09, T13

**Files and modules** app/ai/software nodes, app/api/kb, support service

Ground each recommendation in cited guidance. Refine the search at most once when useful. Ask whether the guidance resolved the issue or offer escalation. Confirmed escalation reuses the creation service and includes the evidence in the ticket for the assigned Support User.

**Verify** — Mocked AC-01, AC-02 and AC-08, including insufficient evidence after two searches, a valid but irrelevant quote, declined escalation and no extra ticket on replay.

#### T15 · P0 · Complete application access

**Depends on** T09, T11, T13

**Files and modules** app/services/access, approval routing, app/ai/access nodes

Validate the application and access level, check existing entitlements, route to the eligible Application Owner with the Approver role and insert approved grants atomically using the unique entitlement key. If two approved requests attempt the same grant concurrently, record the verified existing entitlement as already held on the second ticket.

**Verify** — AC-04 via API plus two different approved tickets for the same Requester, application and level. Reconcile both the new grant and the already-held result after restart. Verify one entitlement and distinct receipts.

#### T16 · P0 · Finish lifecycle and core recovery

**Depends on** T10, T14, T15

**Files and modules** app/services/revisions and recovery, app/ai/limits, integration tests

Test the state/action matrix, permanent edit lock after first start, rejection, revised or rerouted approvals with fresh threads, known failures and uncertain commits. Reconcile the durable decision, grant or allocations before retry. Include bounded startup and periodic checks and follow-up by the assigned Support User under existing transition rules.

**Verify** — Race edits and decisions, skip obsolete checkpoints and consumed approvals, recover lost acknowledgements and test bounded concurrency. Assert AC-05–07, no partial allocation and no repeated side effect.

#### T17 · P0 · Complete the three workspaces

**Depends on** T10, T13, T14, T15, T16

**Files and modules** frontend/app/, frontend/components/, browser tests

Show scoped resource lookup, related requests, SLA targets, citations, revision conflicts, rejection and recovery reasons. Enable only actions available to the Requester, Support User or Approver on that record.

**Verify** — Browser journeys for AC-01–08 using distinct sessions. Reload after a decision, inspect historical citations and verify stale actions prompt a refresh.

### Evaluation and release

#### T18 · P0 · Define the benchmark and trace contract

**Depends on** T08, T11

**Files and modules** eval/cases/, eval/runner, app/ai/telemetry

Prepare 10 development cases (8 functional, 1 security, 1 failure) and 30 held-out cases (22 functional, 4 security, 4 failure). Across both splits, the 30 functional cases include 10 valid requests, 5 clarification cases, 5 duplicate cases, 5 approval cases and 5 rejection cases. Keep each scenario family in one split. Cover restart during an approval wait, repeated approval, tool failure and recovery after a post-execution timeout. Define phase-aware replies, expected fields, states, tools and actions per scenario, stable evidence anchors and a semantic rubric. Tag live, deterministic authorization and injected-failure runs. Export sanitized per-case events for transitions, ordered tool-call history, policy decisions, approval aliases, outcomes, latency, available tokens and estimated model costs. Mark cost as unavailable when usage or pricing is missing.

**Verify** — Validate case counts, split integrity, required scenario coverage, expected states, tools and actions, and trace schema. Check cost estimates against configured rates and verify that missing usage or pricing yields an unavailable estimate. Use sentinel secrets and raw excerpts in fixtures and assert they never enter exports or operational logs.

#### T19 · P0 · Verify and freeze the release candidate

**Depends on** T16, T17, T18

**Files and modules** backend/tests/, frontend tests, eval/, score report

Run deterministic and mocked suites, tune on development only, freeze the model, corpus, packages, settings and prompts, then compare the direct LLM baseline and agent on held-out cases. Compare extraction on identical conversation prefixes using the direct structured probe and agent intake. Review each recommendation against pinned passages. Report deterministic security and injected failures separately. Record denominators, inapplicable actions and failures.

**Verify** — Run pytest, frontend test/build and both evaluator modes against reset fixtures. Check AC-09, including zero observed unauthorized disclosure, unauthorized state change or duplicate fulfillment. Report held-out failures without tuning on those cases.

*Recorded T19 release evidence.* The frozen configuration uses `gpt-5.4-mini-2026-03-17`, `text-embedding-3-small` (1,536 dimensions), `json_schema` and 15 document versions. The [development report](../eval/results/dev/report.md) records 6/8 agent cases passed, 2/8 direct baseline cases passed, and 22/27 probe fields matched. The [held-out report](../eval/results/held_out/report.md) records 15/23, 4/23, and 51/64 respectively. The two held-out replay cases the driver could not complete remain failures in the denominator. The exported traces do not contain the proposed per-step semantic grounding verdicts. The [seed inventory](../data/seed/README.md) describes the verified current fixture counts.

#### T20 · P0 · Release and document the demonstration

**Depends on** T04, T19

**Files and modules** deploy/, README.md, docs/technical-report.md

Run dedicated initialization and deploy frozen images on AWS. Require trusted HTTPS. Document local startup, synthetic accounts, environment variables, architecture, tests, evaluation findings, limitations, cost and operator-controlled teardown. Keep deployed resources available pending explicit operator authorization. Include observed results and traceable versions.

**Verify** — Check trusted HTTPS, HTTP redirect, target health and sizing under concurrent model traffic. Demonstrate all three workflows and restart recovery on the release deployment. Follow README from a clean local environment and reconcile the report with the frozen evaluation output.

The temporary AWS deployment uses opt-in `DemoHttp` in Seoul. See the [deployment runbook](../deploy/README.md#5-verify-routing-and-deployment-mode) for its limitations and the remaining HTTPS release checks.

#### T21 · P1 · Investigate recovery and operational improvements

**Depends on** T20

**Files and modules** app/services/recovery, deployment runbook

If the demo reveals a bottleneck, benchmark recovery backlog handling or propose production hardening. Any implementation requires a measured need and preserves existing controls.

**Verify** — Repeat crash, concurrency and authorization tests and compare recovery time against the released MVP.

## Assumptions and unresolved prerequisites

| Prerequisite | Resolution needed | Work gated |
| --- | --- | --- |
| AWS access | Project owner selects region, confirms spending authorization, service quotas and permissions for ECR, ECS, ALB, networking, RDS, IAM role passing, Secrets Manager and CloudWatch. | T02 readiness, T04 and T20 deployment |
| Domain and TLS | Confirm controlled hostname, DNS access, ACM validation and issued certificate in the ALB region. | T04 can use health-only HTTP. T20 requires trusted HTTPS. |
| Database | Verify the selected regional RDS PostgreSQL release supports pgvector and that the initialization identity can enable it. Pin compatible local engine, vector dimension and saver migrations. | T03 local compatibility, T04 cloud smoke |
| OpenAI | Confirm API key, budget and account access to a model that passes structured-output and native tool-call probes, plus a compatible embedding model. | Live portion of T08 and T13, real-model T19 |
| Runtime configuration | Supply separate application and migration DB credentials, database TLS configuration, allowed browser origin and cookie/CSRF settings, synthetic login secrets, model IDs, prices and spending limits and AWS secret references. Keep secret values outside the repo and report. | Authenticated and deployed demonstrations |
