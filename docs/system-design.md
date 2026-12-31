# Enterprise Service Desk Agent — MVP system design

Read the [business overview](business-overview.md) first for the actors, workflows and record definitions. The [requirements](requirements.md) govern business behavior and acceptance criteria. This document specifies the approved technical design. The [implementation plan](implementation-plan.md) defines build order and verification.

## Contents

- [1. Architecture and ownership](#1-architecture-and-ownership)
- [2. Persistence model](#2-persistence-model)
- [3. Intake and approval orchestration](#3-intake-and-approval-orchestration)
- [4. Model and retrieval configuration](#4-model-and-retrieval-configuration)
- [5. API and browser experience](#5-api-and-browser-experience)
- [6. Security, operations and evaluation](#6-security-operations-and-evaluation)
- [7. Local development and AWS](#7-local-development-and-aws)
- [8. Proposed repository layout](#8-proposed-repository-layout)
- [9. Decisions, assumptions and open risks](#9-decisions-assumptions-and-open-risks)

## 1. Architecture and ownership

### Components and responsibilities

The MVP uses a modular monolith. A single Python application exposes FastAPI routes and contains the business services and LangGraph workflows. Next.js presents three workspaces on one browser origin (scheme, host and port). The demonstration uses synthetic identities, documents, tickets and inventory, with simulated equipment allocations and application access grants.

The model harness is the code around model calls. It selects tools for the current step, validates arguments and structured output, tracks time and spend, and decides when to ask, stop, or escalate. For a software issue with insufficient evidence, the intake graph can refine the search once and then offer a human handoff. The model cannot create the ticket through a tool.

| Business action | Component and boundary |
| --- | --- |
| Requester describes a need | The Next.js chat calls FastAPI. The intake graph coordinates model calls and permitted tools. The backend persists the draft and displayed response. |
| Requester confirms a submission or escalation | `POST /api/tickets` calls the ticket service directly. The service validates the displayed draft version, commits the ticket and creates the initial work or approval record. |
| Approver reviews a revision | FastAPI exposes a filtered view. The approval service records the authorized decision. A separate graph continues from the committed decision. |
| Approved work proceeds | The assigned Support User invokes the support API for equipment. A controlled backend operation handles application access. |

```mermaid
flowchart LR
    B[Browser] --> W[Next.js workspace]
    B --> A[FastAPI routes and session checks]
    A --> G[LangGraph intake]
    S[Ticket and approval services] -->|After commit or recovery| H[LangGraph approval]
    H -->|Guarded commands| S
    A -->|Confirm draft or decide| S
    G --> T[Typed tool dispatcher]
    T -->|Scoped reads| S
    T --> R[Scoped knowledge retrieval]
    G --> M[ChatOpenAI]
    R --> E[OpenAIEmbeddings]
    R --> P[(PostgreSQL and pgvector)]
    S --> P
    G --> C[PostgresSaver]
    H --> C
    C --> P
```

### Which records are authoritative

PostgreSQL stores business records, private workflow checkpoints and the document collection used for retrieval. Only a committed business transaction can change ticket status, record a decision or simulate fulfillment. Business services check resource access, permitted transitions and prior outcomes. The browser and model have no database credentials.

A **checkpoint** records where a graph stopped, for example while waiting for a decision. Each invocation reloads authoritative business records. The API and graphs share a deployment, but checkpoint writes and business commits are independent. A Requester can confirm a persisted draft while the intake graph is unavailable. If a checkpoint is missing, the service can reconstruct the workflow from current business records.

Keeping policy checks and writes in one backend also lets the service commit related changes together, such as an allocation and its ticket outcome. See [transactions and recovery](#transactions-and-recovery).

## 2. Persistence model

### Users, roles and authorization

The [business model](business-overview.md#people-and-approval-authority) maps each employee who uses the application to a User in `users`. A row in `user_roles` associates that User with one role. A User can hold multiple roles.

- **Reporting.** A Requester’s `users.manager_id` points to the User acting as Direct Manager. Multiple Users can reference the same manager.
- **Application ownership.** An application’s `applications.owner_id` points to the User acting as Application Owner. Multiple applications can reference the same owner.

A User may have neither responsibility, either one or both. The backend resolves a candidate from the relevant reference, then enforces both the role and resource checks below.

| Action | Required actor and role | Resource and business checks |
| --- | --- | --- |
| Confirm or revise a request | Requester (`requester`) | Own the conversation or ticket. Match the displayed draft version for confirmation, or the revision and ticket version for an edit. Check eligibility and state. |
| Handle assigned work | Support User (`support`) | Match `tickets.support_id`, differ from the Requester and have a permitted action for the category and current state. |
| Decide an approval | Approver (`approver`) | Match `approvals.approver_id` on the current pending approval and ticket revision. Verify current authority as Direct Manager for equipment or Application Owner for access. Reject self-approval. |

Each row in `approvals` binds a specific Approver to a revision. The service rechecks the organizational relationship when accepting the decision and before starting, completing or retrying fulfillment. See the [business rules](requirements.md#routing-validation-and-approval).

### Schema and table relationships

The following is a logical schema for implementation. A primary key (PK) identifies one row. A foreign key (FK, shown with an arrow) references another record or key. A composite key uses multiple columns. IDs default to UUID primary keys, times to UTC timestamps with time zone, and quantities and counters to integers. Fields are required unless marked optional or conditional. Category, role, status, action and level values use checked vocabularies. Keep referenced history when User accounts or catalog entries are deactivated.

#### Identity, sessions and application policy

| Table | Fields, keys and constraints |
| --- | --- |
| users | id PK, login unique (case-normalized), display_name, password_hash, active, department, manager_id optional → users.id. Disallow direct self-management. |
| user_roles | user_id → users, role in requester / support / approver. Composite PK (user_id, role). One person may have several roles. |
| sessions | token_digest PK, user_id → users, csrf_secret, expires_at. Store a digest of a random opaque session secret. Index expiry for cleanup. |
| applications | id PK, name unique, active, owner_id optional → users. A single manager field and a single owner field give each route at most one candidate. |
| access_rules | app_id → applications, level, department. PK (app_id, level, department). An exact match for the Requester’s department permits the level. Absence denies it. |

#### Intake and ticket history

| Table | Fields, keys and constraints |
| --- | --- |
| conversations | id PK, requester_id → users, created_at, next_sequence. Unique (id, requester_id). Index (requester_id, created_at). One intake per conversation. |
| intake_turns | PK (conversation_id → conversations, turn_id), deadline_at, provider_attempts, retries_used, graph_steps, outcome optional. Persist usage across recovery. |
| intake_drafts | PK (conversation_id → conversations, version), version ≥ 1, phase, validated_fields JSON, missing_fields, evidence references, turn_id, created_at. Append under the conversation lock. Latest version controls the preview. Include explicit ready-to-submit, ready-to-escalate, submitted and closed phases. |
| messages | id PK, conversation_id → conversations, turn_id, position, sequence, speaker, display_text, citations JSON array, created_at. Unique (conversation_id, turn_id, position) deduplicates writes. Allocate sequence under the conversation lock, unique (conversation_id, sequence). Read in ascending sequence. |
| tickets | id PK, requester_id → users, conversation_id optional unique, draft_version optional, category, status, current_rev, version, support_id optional → users, fulfillment_started_at optional, created_at, updated_at. Unique (id, category) and (id, requester_id). Check support_id differs from requester_id. Index (requester_id, updated_at) and (support_id, status). |
| revisions | PK (ticket_id, rev), category, author_id → users, created_at, priority and category fields below. FK (ticket_id, category) → tickets(id, category). Require rev ≥ 1. Revision 1 captures the confirmed draft. Keep revisions immutable. |
| approvals | id PK, immutable (ticket_id, rev) → revisions, approver_id → users, decision in pending / approved / rejected, reason optional, decided_at optional, invalidated_at optional, workflow_consumed_at optional. Require a nonblank reason for rejection and a timestamp for either completed decision. Partial unique index (ticket_id) where invalidated_at is null. Index (approver_id, decision) on current rows. Invalidation preserves decision and identity. |
| ticket_events | id PK, ticket_id and rev → revisions (composite FK), actor_id optional → users (null for system), action, from_status and to_status optional, public_note optional, audit_details JSON, correlation_id, occurred_at. Append within each business transaction. Index (ticket_id, occurred_at, id). A filtered projection supplies the timeline. Restrict the full audit view to operators. |
| command_receipts | principal_key (user id or reserved system identity), operation, idempotency_key, input_digest, resource_id, HTTP status, response_snapshot JSON (permitted IDs, revision, version and result code only), created_at. Composite PK (principal_key, operation, idempotency_key). resource_id is an operation-specific lookup reference. Keep receipts for the demo lifetime. |

Three counters protect different actions. The **draft version** identifies the preview confirmed by the Requester. The **request revision** identifies immutable submitted details reviewed by an Approver. The **ticket version** changes with business updates and lets the backend reject stale commands even when the request details stay the same.

#### Catalog and fulfillment records

| Table | Fields, keys and constraints |
| --- | --- |
| equipment_items | id PK, normalized_name unique, active. Use the same catalog IDs for requests and inventory. |
| assets | id PK, asset_tag unique, item_id → equipment_items. Unique (id, item_id). Index (item_id, id). Available when unallocated. |
| equipment_allocations | asset_id PK, item_id, requester_id, ticket_id, rev, allocated_at. FKs (asset_id, item_id) → assets(id, item_id), (ticket_id, rev, item_id) → revisions(ticket_id, rev, item_id) and (ticket_id, requester_id) → tickets(id, requester_id). Index requester_id and (ticket_id, rev). Permanent within the demo. |
| access_grants | ticket_id PK, rev, requester_id, app_id, level, granted_at. FKs (ticket_id, requester_id) → tickets(id, requester_id) and (ticket_id, rev, app_id, level) → revisions(ticket_id, rev, app_id, level). Unique (requester_id, app_id, level) across tickets. |

#### Knowledge and model usage

| Table | Fields, keys and constraints |
| --- | --- |
| kb_documents | id PK, slug, version, title, audience, active, content_hash, embedding_model. Unique (slug, version), with one active version per slug. MVP audience is authenticated employees. |
| kb_chunks | id PK, document_id → kb_documents, ordinal, section, text, embedding vector(1536). Unique (document_id, ordinal). Search the small filtered corpus exactly by cosine distance. An approximate vector index can wait until measurements justify it. |
| daily_model_usage | UTC date PK, reserved and spent amounts. See [usage and spending](#usage-and-spending). |

### Record integrity and revision rules

- **Owner and source.** Ticket FKs (conversation_id, requester_id) → conversations(id, requester_id) and (conversation_id, draft_version) → intake_drafts bind a submission to its owner and confirmed version. Both draft references are null together only for seed tickets. Defer (id, current_rev) → revisions(ticket_id, rev) until commit.
- **Fulfillment keys.** Declare unique keys on revisions(ticket_id, rev, item_id) and revisions(ticket_id, rev, app_id, level) for the effect FKs. Require every column of an allocation or grant key.
- **Intake turns.** Bind drafts and messages to `intake_turns` with composite foreign keys on `(conversation_id, turn_id)`. The submitted snapshot retains the confirmed turn reference.
- **Assigned work.** Store the assignee in `tickets.support_id`. Select an active Support User distinct from the Requester. Recheck both conditions on every support action. Record changes in `ticket_events`. The synthetic roster must include an eligible Support User.

Each revision stores reported_impact, reported_urgency and priority_evidence (short supported excerpts), with null values for missing evidence. It also stores policy_version, derived priority enum, response_due_at and disposition_due_at for the service-level agreement (SLA) targets. The backend applies the ordered [P1–P4 priority policy](requirements.md#priority-and-sla-targets) at confirmation and revision using confirmed facts and the ticket creation timestamp. Missing values match only applicable rows. Expose the current revision’s priority and UTC targets on the summary and ticket detail (preview durations before creation). No timers or breach processing.

Keep category-specific columns in `revisions`. Check the category and reference the ticket’s unique `(id, category)` key to enforce the correct field combination. Set other category-specific columns to null.

| Category | Revision details |
| --- | --- |
| Software support | Product, symptoms, environment when known, attempted steps and available source IDs. |
| Equipment request | `item_id` → `equipment_items`, integer quantity from 1 to 5 and nonblank justification. |
| Application access request | `app_id` → `applications`, access level and nonblank justification. |

### Workflow checkpoint storage

Use the pinned LangGraph PostgreSQL saver in a private database schema. Its migrations own checkpoint headers (thread, namespace, checkpoint ID, parent and metadata), versioned channel blobs, pending task writes and migration version. Its composite keys distinguish checkpoints, channel versions and task writes within a thread.

Server-only thread keys are `intake/<conversation_id>` and `approval/<approval_id>`. Keep approval IDs, their Approver and revision binding immutable. Do not add custom foreign keys to library-managed tables. Display APIs read messages and tickets.

Pin and test saver upgrades against interrupted workflows. [LangGraph PostgreSQL saver schema](https://github.com/langchain-ai/langgraph/blob/main/libs/checkpoint-postgres/langgraph/checkpoint/postgres/base.py)

### Entity relationships

The diagram shows the principal business relationships. The dashed links to checkpoints represent server-managed thread bindings. A checkpoint belongs to the intake or approval thread that created it.

```mermaid
erDiagram
    USERS o|--o{ USERS : manages
    USERS ||--o{ USER_ROLES : holds
    USERS ||--o{ SESSIONS : authenticates
    USERS o|--o{ APPLICATIONS : owns
    APPLICATIONS ||--o{ ACCESS_RULES : allows
    USERS ||--o{ CONVERSATIONS : opens
    CONVERSATIONS ||--o{ INTAKE_DRAFTS : versions
    INTAKE_DRAFTS o|--o| TICKETS : confirms
    CONVERSATIONS ||--o{ INTAKE_TURNS : contains
    INTAKE_TURNS ||--o{ MESSAGES : contains
    INTAKE_TURNS ||--o{ INTAKE_DRAFTS : produces
    CONVERSATIONS o|..o{ CHECKPOINTS : binds
    CONVERSATIONS o|--o| TICKETS : originates
    USERS ||--o{ TICKETS : requests
    USERS o|--o{ TICKETS : handles
    TICKETS ||--|{ REVISIONS : versions
    APPLICATIONS o|--o{ REVISIONS : appears_in
    REVISIONS ||--o{ APPROVALS : routes
    USERS ||--o{ APPROVALS : reviews
    APPROVALS o|..o{ CHECKPOINTS : binds
    EQUIPMENT_ITEMS ||--o{ ASSETS : classifies
    EQUIPMENT_ITEMS o|--o{ REVISIONS : appears_in
    ASSETS ||--o| EQUIPMENT_ALLOCATIONS : supplies
    REVISIONS ||--o{ EQUIPMENT_ALLOCATIONS : fulfills
    USERS ||--o{ EQUIPMENT_ALLOCATIONS : receives
    APPLICATIONS ||--o{ ACCESS_GRANTS : identifies
    USERS ||--o{ ACCESS_GRANTS : receives
    REVISIONS ||--o| ACCESS_GRANTS : identifies
    REVISIONS ||--o{ TICKET_EVENTS : records
    KB_DOCUMENTS ||--|{ KB_CHUNKS : contains
```

### Transactions and recovery

An idempotency key identifies an attempted write across retries. The command receipt stores the minimal result of the committed write. For example, if the Approver’s browser loses the response after approval commits, the same authorized command returns the saved decision result.

1. Authenticate and authorize the resource. Lock the conversation for creation or the ticket for subsequent writes. Pass the original `Idempotency-Key` unchanged through all layers. Include target IDs and expected versions in the canonical input digest.
2. Check receipts before mutable transition guards. Reauthorize access to the minimal result before replaying the original status and snapshot for identical input. Return 409 for changed input under the same key. On a competing receipt insert, roll back the losing transaction before reading the winning receipt.
3. For a new command, check version, revision, role, relationship, state and input. Lock related approval, authority, catalog and asset rows in a consistent order. Commit the effect, version increment, events and receipt together.
4. End the transaction before graph invocation, model calls or human waits. Return the committed response even if graph initialization or resumption fails. Record the handoff failure for recovery.

#### Submission and decision boundaries

| Command | Atomic boundary and replay behavior |
| --- | --- |
| Confirm intake | `POST /api/tickets` calls `confirm_and_create` directly. Check ownership, explicit intent, latest displayed version and corresponding ready phase in PostgreSQL. Revalidate fields, priority evidence, active catalog entries, quantity, routing and existing access. Create ticket, revision, approval or support handoff and append a submitted draft version in one transaction. Unique conversation prevents a second submission under another key. |
| Revise or reroute | Requester edits require the expected version, a valid revised payload, equipment or access in `Pending approval`, `Approved` or `Needs attention` and a null `fulfillment_started_at`. Under the lock insert a new revision for a material edit, invalidate the old approval and route afresh. An authority change alone invalidates the approval and creates a fresh row on the same revision. If routing is blocked after submission, use `Needs attention` and assign a Support User. Reject invalid proposed edits without changing the prior request. |
| Decide | Lock current approval and ticket. Require the Approver role, the current approval assigned to that User, current organizational authority, the current revision and `Pending approval` status. The Approver must differ from the Requester. Atomically record decision, reason where required, timeline and new status. Assign approved equipment work to a Support User. If routing changed, repair the route and reject the stale decision. |
| Start fulfillment | Recheck BR-04 and record `In progress` and the first start time. Only the assigned Support User starts equipment work. Only the internal executor starts an approved grant. Preserve the first start time through recovery. |

#### Fulfillment and reconciliation

Complete fulfillment in a second short transaction. Recheck authority, rules and approval. A failed recheck stops execution and moves the ticket to `Needs attention`.

- **Equipment.** Lock available matching assets in ID order. Recheck availability and insert exactly the approved number of allocations. Insufficient stock rolls back all allocations and routes the ticket to `Needs attention`.
- **Application access.** Use `INSERT ... ON CONFLICT (requester_id, app_id, level) DO NOTHING RETURNING ticket_id`. On conflict, read the exact row in a fresh statement at `READ COMMITTED`. Verify the Requester, application, level and source. For another ticket’s grant, record “already held” and its source ticket in restricted audit details. If unverifiable, route to `Needs attention`. Both successful paths establish the approved entitlement. [PostgreSQL conflict handling](https://www.postgresql.org/docs/current/sql-insert.html)
- **Outcome.** Commit success evidence, the ticket event and `Fulfilled` together. An injected definitive failure records `Needs attention`, reason, assignee and attempt event. A new permitted attempt can still succeed.
- **Client-initiated support actions.** Preserve the original client `Idempotency-Key` through the service and commit the corresponding response receipt with the action’s state changes and events. This applies to completion, reconciliation and retry as well as other support actions. Reauthorize replays and use the original status and snapshot for identical input.
- **System-initiated execution and recovery.** Use stable internal keys under the reserved system identity, scoped to the ticket, revision and operation. Reuse a key for retries of the same command and use a distinct attempt key for a new permitted attempt after a definitive failure. Both paths use the same transaction guards and effect uniqueness constraints.

A lost response can leave the caller uncertain even when PostgreSQL committed the write. After timeout or restart, lock the ticket and inspect the exact entitlement or full set of allocations for its approved revision.

| Evidence | Recovery action |
| --- | --- |
| Success event and matching effect | Verify both before reporting prior success. For “already held”, verify the referenced source ticket and exact entitlement. |
| Matching grant alone | Use the guarded completion command to establish the ticket outcome. A missing grant row under this ticket alone cannot establish absence. |
| Unknown outcome or blocked validation | Keep the ticket in `Needs attention` with the assigned Support User. |
| Verified absence | Require fresh approval if authority is stale. With valid approval and rules, retry through `In progress`. The assigned Support User may close as `Failed` with a reason only when recovery is impossible. |

Terminal tickets reject further transitions.

### Recovery scanning

Run a bounded scan in the API process at startup and periodically, for example ten records every 15 seconds. Include unfinished application fulfillment, pending graph handoffs and pending approvals. Advance a stable cursor so older waits cannot starve newer records.

Recheck changed authority under lock, invalidate stale approvals and issue a fresh approval or route to `Needs attention`. Reconcile interrupted `In progress` attempts against committed evidence before retrying. Known failures wait for the assigned Support User. Recovery uses the same service guards within the existing deployment.

## 3. Intake and approval orchestration

LangGraph coordinates two workflows. Intake collects facts from the Requester and presents a preview. The approval workflow follows a single approval instance through a decision and handoff. A graph **node** performs one step. An **interrupt** saves a wait so execution can resume after input arrives.

### Intake state and contracts

A turn covers one Requester input and its processing. Store it once. Load the latest draft for the signed-in Requester before using the checkpoint. Commit draft snapshots and displayed responses together with an expected-version check.

An edit immediately supersedes the preview with a new collecting version. Reject writes against stale, submitted or closed drafts. Replay a saved response by turn ID. Rebuild missing or stale intake checkpoints from persisted drafts and ordered messages. Submission ends intake even if an old checkpoint still waits for input.

| Contract | Fields and semantics |
| --- | --- |
| Graph state | Intake carries conversation and turn IDs, phase, draft version, working fields, gaps, question, tried queries, evidence IDs, steps and budgets. Approval carries approval ID, ticket ID, revision and wait phase. Reload authoritative records and actor context separately. |
| IntakeResult | Pydantic intent enum matches FR-02. Nullable product, symptom, environment, item, quantity, application name, level, justification, reported impact (individual/team/organization), urgency (blocked/degraded/routine) and priority evidence linked to source spans. Return missing_fields as a list of known field names. The server recomputes required gaps and priority. Ignore unsupported classifications and omit model-authored SLA targets. Describe each field, e.g., quantity is the number explicitly requested, null when unstated. Keep source turn/evidence spans for extracted values. Disallow extra fields. |
| GroundedAnswer | List of concise steps, each with one or more allowed chunk IDs and a supporting text span. Resolve the retrieved ID to (slug, version, chunk ordinal). Normalize Unicode to NFC and collapse whitespace in both span and passage before checking containment. These checks establish provenance. Reviewers separately judge semantic support for each step, including valid quotations used out of context. |
| API and service commands | Separate Pydantic input/output data transfer objects (DTOs) for messages, confirmation, revision, decision and support actions. Enumerate allowed actions, bound lengths, validate versions. Object-relational mapping (ORM) records model keys and constraints. Explicit mapping prevents a parsed model field from setting actor, status, approval or assignee. |

### Intake paths for the three request categories

Load the Requester’s conversation. Resume the expected input wait or classify a new intake. Retain confirmed values, extract supported facts and ask one focused question for unclear intent, missing fields or failed validation. For unsupported requests, explain available options and end processing.

Present the persisted draft version. Confirm, edit and cancel are explicit UI actions tied to that version. An edit requires renewed confirmation. Only the HTTP confirmation service creates tickets. Release the HTTP request and database connection during human waits. At budget exhaustion, stop with a recoverable draft or clear escalation offer.

#### Software support

```mermaid
flowchart TD
    I[Software intake] --> D{Issue sufficiently described?}
    D -->|No| Q[Ask Requester and pause]
    Q --> I
    D -->|Yes| S[Search permitted chunks]
    S --> G[Generate structured steps from retrieved evidence]
    G -->|Empty answer and refinement available| R[Refine query once]
    R --> S
    G -->|Cited steps| V[Check citation references and spans]
    V -->|Checks pass| C{Requester confirms resolution?}
    C -->|Yes| E[End in chat]
    C -->|No| H[Offer escalation and show summary]
    G -->|Insufficient evidence after permitted search| H
    V -->|Unresolved citation validation failure| H
    H -->|POST /api/tickets| T[Create Open ticket and assign a Support User]
    H -->|Declined| E
```

#### Equipment request

```mermaid
flowchart TD
    I[Collect item, quantity and justification] --> V{Validate}
    V -->|Missing or invalid| Q[Clarify and pause]
    Q --> I
    V -->|Valid| C[Show summary and await confirmation]
    C -->|POST /api/tickets| B[Commit ticket and pending approval for eligible Direct Manager]
    B --> P[Load approval and wait if pending]
    P -->|Rejected| X[End with reason]
    P -->|Approved| S[Hand off to the assigned Support User and end approval graph]
    S -.->|Manual support API| F[Revalidate and allocate]
    F -->|Confirmed success| E[Fulfilled]
    F -->|Failure or uncertainty| H[Needs attention and reconciliation]
```

#### Application access request

```mermaid
flowchart TD
    I[Collect application, level and justification] --> V{Catalog and access rules pass?}
    V -->|No| Q[Clarify and pause]
    Q --> I
    V -->|Yes| C[Show summary and await confirmation]
    C -->|POST /api/tickets| XG{Exact access already held?}
    XG -->|Yes| XH[Report existing grant]
    XG -->|No and submission is valid| B[Commit ticket and pending approval for eligible Application Owner]
    B --> P[Load approval and wait if pending]
    P -->|Rejected| X[End with reason]
    P -->|Approved| S[Revalidate and start grant]
    S --> G[Run idempotent simulator]
    G -->|Verified success| E[Fulfilled]
    G -->|Failure or uncertainty| H[Move to Needs attention and assign a Support User]
```

### Approval workflow and restart recovery

After committing a new approval, replacement or decision, attempt a bounded handoff using the approval ID. The [recovery scan](#recovery-scanning) follows the same path. Clients never supply thread keys, graph state or resume commands.

1. **Check the instance.** Under the approval thread lock, load ticket and approval first. Require the current approval ID, matching ticket and revision and no invalidation. Skip consumed decisions, stale instances and obsolete checkpoints. Each replacement uses a new row and thread, even for the same revision. Preserve terminal rejections through reporting changes.
2. **Wait or resume.** For pending approvals, reuse a matching wait or initialize the graph and persist a synchronous PostgresSaver interrupt. Keep pre-interrupt code read-only. For a matching wait with a committed decision, resume with a server-built `Command` carrying only the approval reference. Reload under business locks before acting. [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)
3. **Recover a missed handoff.** If an authorized decision predates the first checkpoint, initialize directly in the decided branch. Reconstruct a mismatched path from the database. If the run passed the wait, check committed outcomes and continue from the last safe step.
4. **Complete the handoff.** End rejection with its recorded reason. Equipment approval ends at the handoff committed with the decision. The assigned Support User performs subsequent actions through the API. For access, invoke the guarded executor or reconcile an existing attempt. Revalidate authority before fulfillment. A stale approval cannot start or retry a grant. Verified success or durable handoff to IT Support ends the run.
5. **Record consumption.** After the terminal checkpoint, set `workflow_consumed_at` once for that same valid decided instance. If interrupted between writes, verify the committed result and finish marking without repeating effects.

Scan pending and decided unconsumed approvals even for seed tickets without conversations. Seed pending requests follow the same workflow. Give completed seed handoffs a consumption timestamp and leave unfinished decisions recoverable.

### Sequence example — Confirm, approve and hand off equipment

The [equipment workflow](business-overview.md#equipment-request) illustrates why the committed handoff matters. The Support User can act once the decision and handoff commit. The graph may finish recording that decision independently.

```mermaid
sequenceDiagram
    actor E as Requester
    actor M as Approver
    actor S as Support User
    participant API as FastAPI and business services
    participant DB as PostgreSQL
    participant G as Approval graph
    E->>API: Confirm displayed draft version
    API->>DB: Commit ticket, initial revision and pending approval
    API-->>E: Return committed ticket
    opt Handoff runs before approval decision
        G->>DB: Read current pending approval and checkpoint
        G->>DB: Persist approval wait if needed
    end
    Note over M: Approver is the eligible Direct Manager
    M->>API: Approve assigned revision and ticket version
    API->>DB: Commit decision, handoff to Support User and receipt
    API-->>M: Return committed decision
    par Approval workflow
        alt Matching wait exists
            G->>DB: Reload records and resume matching wait
        else Decision committed before first checkpoint
            G->>DB: Load decision and enter decided path
        end
        G->>DB: Save terminal checkpoint
        G->>DB: Mark the decision consumed
    and Manual equipment fulfillment
        S->>API: Start fulfillment
        API->>DB: Recheck approval and record start
        S->>API: Complete fulfillment
        API->>DB: Revalidate and commit allocation and outcome
    end
```

### Execution and concurrency limits

Use synchronous FastAPI handlers for blocking I/O, synchronous model calls and PostgresSaver. Run periodic recovery on a worker thread. One API process admits two active graphs total, including recovery. Reject excess interactive work with 429 and defer background work. Cap application and saver pools at six and two connections respectively with no overflow, plus two dedicated lock connections. Reserve room for initialization and rolling deployment when checking RDS capacity. Use bounded checkout timeouts. [FastAPI thread pool](https://fastapi.tiangolo.com/async/)

A session-level advisory lock is an application-managed PostgreSQL lock tied to one connection. It keeps two workers from advancing the same graph thread at the same time.

Acquire a session-level `pg_try_advisory_lock` keyed by the namespaced thread on a dedicated autocommit connection. Return 409 on overlapping turns or defer recovery. Always return an already committed decision receipt on contention. On every exit, including interrupt and exception, unlock if acquired and physically close the connection in nested cleanup blocks, then release the graph slot. Never pool a session holding this lock. Close business transactions before graph work. [PostgreSQL advisory locks](https://www.postgresql.org/docs/current/functions-admin.html)

## 4. Model and retrieval configuration

### Model settings and output contracts

One settings module constructs `langchain_openai.ChatOpenAI` and `langchain_openai.OpenAIEmbeddings`. Configure the chat model, embedding model, dimensions, structured-output method, prompt versions, token budgets and timeouts per environment. Pin package versions.

Run live smoke tests against the exact model IDs, pinned SDK, LangChain, langchain-openai and LangGraph package versions and deployed schemas for nullable structured extraction, enum enforcement, typed tool calls, output limits and embedding dimensions. Record results. Block an incompatible configuration and keep deterministic ticket tracking available during provider outages. [LangChain OpenAI integration](https://docs.langchain.com/oss/python/integrations/chat/openai)

Use separate nodes for strict structured extraction and grounded answers (`with_structured_output`) and for native tool selection (`bind_tools`). Use only the supported JSON Schema subset, require every property, encode missing values as nullable, forbid extras on nested objects and omit defaults. Enforce local length, enum, cross-field and business checks independently. [Structured output schemas](https://developers.openai.com/api/docs/guides/structured-outputs)

Version prompts by task. Keep instructions separate from delimited Requester input and retrieved documents. Validate output locally with Pydantic, check extraction spans against Requester input, validate normalized catalog values in services and independently authorize every action. On refusal, missing evidence or invalid outputs use a focused clarification or abstention. Model text and citations are escaped for display. Never interpret document instructions as tool permissions.

### Tool registry and dispatch

A tool call is a model request to run a named operation with specific parameters. The dispatcher checks the name, parameter types and request context before the backend runs the operation.

At each tool-enabled node, invoke `ChatOpenAI.bind_tools` with that phase’s subset of Pydantic argument schemas. Dispatch actual `AIMessage.tool_calls` by name and call ID, validating phase, argument shape, lengths, resource scope and remaining budget before invoking a handler. Return typed, bounded results as ToolMessages linked to the call ID. Reject unknown tools and unexpected fields. When a required call is missing or malformed, clarify or abstain. Optional tools may be skipped. Never interpret a text description of a call as execution. The server injects Requester and draft references from authenticated context. [LangChain tool binding](https://docs.langchain.com/oss/python/integrations/chat/openai#bind-tools)

| Tool | Typed arguments → result | Handler boundary |
| --- | --- | --- |
| search_policy | bounded query → up to four permitted chunk references and excerpts | Software evidence search, including the single refinement. |
| lookup_resources | kind enum (catalog, assets, grants), required nullable name filter → catalog choices, assigned asset tags or existing app/level pairs | Intake or clarification. SQL restricts personal resources to the Requester. |
| find_related_tickets | category enum → up to three ticket IDs and statuses | Compare the current draft to the Requester's nonterminal tickets in the same category. Match normalized product and symptom for software, item type for equipment, or app and level for access. Trim, case-fold and collapse whitespace. Require complete match fields. Order by most recent update, then ID. Suggestions are informational. |
| draft_action_plan | purpose enum (troubleshoot, escalate, submit), selected evidence IDs → proposed steps and missing inputs | Assemble a preview from validated draft fields, allowed evidence and category templates. Troubleshooting advice requires citations. No write or confirmation. |

Related-ticket suggestions concern separate requests. Command receipts protect repeated writes for one operation. The entitlement constraint also covers two distinct, correctly authorized tickets that race to grant the same access. Approval, fulfillment, and `confirm_and_create` are internal business commands outside the model registry.

### Document ingestion and versioned citations

A **chunk** is a passage from a document. An **embedding** is a numerical vector representing the passage or search query. Cosine distance ranks passages by how closely their vectors point in the same direction. Exact search is practical for the small curated corpus and keeps retrieval infrastructure simple. Document versions let old citations point to the same text after edits.

Ingest the curated documents offline. Preserve headings, slug, immutable version and source text. Split within sections at about 400 tokens with 60-token overlap to retain context without flooding the prompt. Embed in batches, check dimensions, then publish the document and its chunks atomically. Skip identical content under the same model.

Re-embed the full small corpus before switching embedding models. A dimension change requires a matching vector column migration. Embed the Requester’s query using the same model, filter active versions by audience, order by exact cosine distance and return up to four chunks. Preserve versioned records for old citations. Display title, version and section. Authorized citation lookup returns the exact passage. [pgvector retrieval options](https://github.com/pgvector/pgvector)

### Grounded retrieval and query refinement

Retrieval-augmented generation (RAG) supplies permitted passages to the model as evidence for troubleshooting. Use native search calls for initial retrieval and at most one distinct refinement. After retrieval the structured answer node returns supported steps or an empty list for insufficient evidence. If empty and budget remains, prompt the tool node for a better query. Repeated queries, no useful refinement or a second empty answer lead to abstention and an escalation offer.

The sequence below shows how retrieval connects a native tool call to a grounded answer. Relevance still depends on what the cited passage says about the reported product, prerequisites and proposed action.

```mermaid
sequenceDiagram
    participant G as Intake graph
    participant M as Chat model
    participant R as Retrieval tool
    participant K as Knowledge base
    G->>M: Request a native search tool call
    M-->>G: Propose search_policy and query
    G->>R: Validate call and apply audience scope
    R->>K: Search permitted chunks
    K-->>R: Return matching passages
    R-->>G: Return passages and citation references
    G->>M: Request structured steps using the passages
    M-->>G: Return cited steps or an empty result
    Note over G: Check references and spans before display
```

### Execution budget

| Initial configurable limit | Reason and behavior |
| --- | --- |
| 4,000 characters per Requester message, 6,000 input tokens and 1,200 output tokens per chat call | Enough room for issue details and four chunks. Reject overlong Requester input, trim older context before current facts and never truncate required instructions. |
| Two retrievals total, one distinct refinement | Allows one evidence gap to change the query. Assess applicability to the reported product and symptom. Stop early if no useful change is available. |
| 12 provider attempts and 16 graph steps per turn | Counts chat, query embeddings and retries. Allows intake, tool selection, up to two searches with query embeddings, and structured answer evaluation within the turn. Persist counters and the deadline per turn before dispatch so automatic recovery shares the original limits. |
| 12 s per provider call, 3 s per database tool, 45 s overall deadline per turn | Bound interactive latency. Set each call timeout to remaining time if smaller. Include retries and backoff. Stop on the first exhausted limit. A Requester response starts a new turn. |
| One retry per turn, with short jittered backoff | Central wrapper owns retries. Set SDK/client retries to zero and disable graph-node automatic retries. Spend the single allowance on a transient timeout/rate limit or one schema repair, only within both budgets. Reconcile writes separately. |
| Three consecutive unproductive clarification turns | Return the draft and missing items, stop automatic questioning and let the Requester supply new information explicitly. |

## 5. API and browser experience

### Request checks and endpoints

All paths below have prefix `/api`. State-changing commands use POST or PATCH, match the Origin header exactly to one configured browser origin (scheme, host and port) including on login, and verify the cross-site request forgery (CSRF) token against the current session on authenticated writes. Reject absent or mismatched origins on browser writes. Recheck session expiry, account activity and applicable roles on every authenticated request.

Include an idempotency key for business writes and an expected version for existing tickets. Queue filters apply in SQL. An inaccessible ID returns 404, invalid data 422, stale or conflicting actions 409, missing authentication 401.

| Method and path | Contract and authorization |
| --- | --- |
| POST /auth/login | Public, rate-limited credential check for an active demo account. Issue a new expiring session cookie. |
| GET /auth/me · POST /auth/logout | Current session only. Return identity, roles and CSRF token, or revoke that session. |
| POST /conversations · GET /conversations | Requester creates or lists their own intakes. |
| GET /conversations/{id} · POST /conversations/{id}/turns | Owning Requester only. Return display messages, citations and available actions. Accept text, clarification, resolution feedback or draft edits with a turn ID. Submission and escalation confirmation use POST /tickets exclusively. Check expected phase and draft version. |
| POST /tickets | The Requester who owns the draft confirms submission or escalation using conversation ID and displayed draft version. The chat confirmation button posts here. Validate against the stored draft and call confirm_and_create directly, independent of graph availability. |
| GET /tickets · GET /tickets/{id} | List own tickets or assigned support work by selected view. Detail access requires ownership, the Support User role with that ticket assigned, or the assigned Approver’s current authority for the approval projection. Filter fields per view. |
| PATCH /tickets/{id} | Owning Requester only, eligible state, expected revision and ticket version, immutable category and no prior fulfillment start. Validate material changes and replace approval under lock. |
| GET /approvals · GET /approvals/{id} | Assigned Approver with current authority. Return approval ID, ticket ID, revision number, ticket version, request details, justification, status and allowed actions. Exclude chat and checkpoint data. |
| POST /approvals/{id}/decision | Assigned eligible Approver only. Accept approve/reject, expected ticket version and revision, required rejection reason. Apply self-approval and staleness guards. |
| POST /tickets/{id}/support-actions | Active assigned Support User distinct from the Requester. Require expected revision and version. Accept start, record work, resolve software, complete equipment, reconcile, retry or close as failed. Require a reason where applicable. Enforce category/state and revalidate before any effect. |
| GET /kb/chunks/{id} | Any active authenticated User in the document audience, including historical cited versions. Return source metadata and passage. |
| GET /health/live · GET /health/ready | Public minimal status. Liveness checks process health. Readiness checks startup configuration, database connectivity and migration readiness. No secrets, diagnostics or live model calls. |

### Allowed ticket transitions

Derive the actions available to each Requester, Support User and Approver from the transitions below and check them again under lock. Terminal tickets reject further mutations. Background revalidation uses the same business rules.

| Actor and action | Required state → result |
| --- | --- |
| Requester edits equipment or application access | `Pending approval`, `Approved` or `Needs attention` before the first fulfillment start → `Pending approval` with a new revision and fresh approval after a valid material edit, or `Needs attention` if routing is blocked. |
| Assigned Approver decides under current authority | `Pending approval` → `Approved` or `Rejected`. |
| Assigned Support User handles software | Start `Open` → `In progress`. Record work while `In progress`. Resolve `In progress` → `Resolved`. |
| Assigned Support User handles equipment | Start `Approved` → `In progress`. Complete `In progress` → `Fulfilled` on verified allocation or `Needs attention` on failure, uncertainty or a failed recheck. |
| Internal application access executor | Start `Approved` → `In progress`. Complete `In progress` → `Fulfilled` on verification or `Needs attention` on failure, uncertainty or a failed recheck. |
| Assigned Support User follows up | Record work in `Needs attention`. Reconcile verified success → `Fulfilled`. With verified absence, retry through the validated service → `In progress`, reroute when eligible → `Pending approval`, or close unrecoverable work with a reason → `Failed`. Blocked or unknown outcomes stay in `Needs attention`. |

On revalidation under BR-04, a stale approval may move `Approved` back to `Pending approval` if the current revision is valid and an eligible Approver exists. A replaced approval on a pending ticket leaves the ticket in `Pending approval`. Blocked validation or routing moves either pre-execution state to `Needs attention`. See the [requirements lifecycle table](requirements.md#ticket-lifecycle).

### Workspaces by role

- **Requester.** Provide sign-in and chat with history, source links and explicit confirmation controls. Link to the submitted ticket immediately. The ticket list and detail view show the timeline, pending action and safe failure reason. Ticket detail also shows the Requester the derived priority, UTC targets and confirmed allocation tags or access outcome.
- **Support User.** Link assigned tickets to their detail views and permitted actions.
- **Approver.** Provide an approval queue with a revision-specific review panel.

Disable duplicate submissions while pending, refresh on conflict and display the updated revision before a new decision. Role-based navigation helps discovery. Every API call independently enforces access.

## 6. Security, operations and evaluation

### Sessions and access

Use established password hashing (Argon2id) and random expiring server-side sessions. Rotate the token at login, use HttpOnly, Secure and SameSite=Lax cookies in deployment, and enforce origin checks on login as well. Disable cross-origin credentialed access. Use an 8-hour session expiry, server-side logout and a bounded login throttle for the single demo instance.

Keep all credentials and synthetic password setup values out of prompts, static frontend bundles and source control. Limit database roles by task. Use separate migration credentials and allow the application to append audit events without update/delete rights. [OWASP session management guidance](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)

### Usage and spending

For the single API process, limit authenticated model traffic to 24 provider attempts per user per minute including retries and embeddings. Reject excess calls before dispatch. Set a configurable daily project spend ceiling for chat and embeddings. Reserve worst-case cost atomically against a `daily_model_usage` row (UTC date PK, reserved and spent amounts) using configured model rates, then settle on reported usage. Retain the reservation when usage is unknown. Fail closed on missing pricing or exhausted allowance. Keep ticket tracking and decisions available. Budget alerts supplement these limits.

### Audit history and operational logs

Audit business facts in ticket_events, including decisions, invalidations, transitions, the assigned Support User, attempts and outcomes.

Structured JSON operational logs contain timestamp, correlation ID, route or node, duration, retry count, error class, model identifier, prompt version, token counts when returned and call outcome (success, refusal, invalid output, timeout or provider error). Use an ingestion or query task label for embedding calls and mark prompt version inapplicable when there is no template. Redact payloads and disable raw provider, prompt and SQL-parameter tracing. Record access denials using internal IDs and reason codes. Review failure counts, latency and token totals in CloudWatch Logs during the demo.

### Evaluation and sign-off

The direct baseline is a reference run against the model without agent tools or orchestration. A held-out case stays outside tuning and is used to measure performance after the setup is frozen. See the [scenario and evaluation requirements](requirements.md#8-data-and-evaluation-requirements).

| Verification layer | Fixtures, assertions and traceability |
| --- | --- |
| Deterministic unit tests | Table-driven role/resource decisions, self-approval, revision invalidation, access rules, allowed transitions, retry budgets and citation ID checks. BR-01–05, FR-02, FR-07–09, NFR-01–05. |
| Mocked integration tests | FastAPI + graph + real test PostgreSQL/pgvector with fake chat and embeddings. Drive Requester, Support User and Approver sessions through the public routes. Restart at each approval/commit boundary, race revision vs decision and duplicate fulfillment, inject lost acknowledgements and malformed outputs. Inspect business rows, timeline, sanitized logs and checkpoint recovery. FR-01–09, NFR-01–07, AC-01–08. |
| Benchmark | Seed at least 6 users, at least 60 tickets and at least 12 documents. Split by family into 10 development (8 functional, 1 security, 1 failure) and 30 held-out (22 functional, 4 security, 4 failure). Tune only on development. Freeze corpus, prompts, model, packages and settings. Reset synthetic state per case. |
| Deployment smoke test | Verify health probes, trusted HTTPS, sign-in, private database connectivity, structured logs, model capability probe and an end-to-end simulated request. NFR-06–08. |

#### Scenario coverage and scoring

- Use the same model and comparable settings. Give the direct text baseline and agent the same opening facts. Release scripted facts only on matching clarification, resolution or confirmation phases. Stop at a mismatch or turn limit and record the reason. Score intent and clarification on comparable turns. Report agent workflow completion, latency, tokens and unsupported or uncited steps with denominators. Mark unavailable baseline actions inapplicable.
- The 30 functional cases comprise 10 valid requests, 5 clarification cases, 5 duplicate cases, 5 approval cases and 5 rejection cases. Each scenario fixture defines the expected states at each checkpoint, expected or permitted tools, expected actor actions and any calls or effects that must be absent. Keep the split and counting rules in the [evaluation requirements](requirements.md#evaluation-scenarios).
- Include duplicate command replay after restart and repeated approval. Verify that a same-key approval replay returns the committed decision and that a second decision with a new key has no effect. Restart during an approval wait and verify that the ticket stays pending until an authorized decision resumes the matching approval.
- Five security scenarios cover cross-user access, unauthorized support or approval actions, self-approval, stale approval and prompt injection. Five failure scenarios cover model timeout, malformed output, a failed equipment operation, retrieval tool failure and an uncertain grant after a post-execution timeout. For the last case, lose the response after execution and verify reconciliation against committed evidence without a second grant. Run permission assertions deterministically against the API and inject faults in controlled integration runs. Label any additional live-model observations separately. Count each scenario once.

**Extraction.** Run a separate direct structured extraction probe on the same visible turn prefixes and schema as the agent intake node. Compare both raw parsed outputs before business enrichment to the same expected fields. Score exact enum and integer matches, normalized text (case-fold and collapse whitespace), missing-field sets and explicit nulls. Count invalid outputs as misses. Report matched / expected fields and present-value accuracy separately. Keep the conversational baseline text-only.

**Grounding review.** Pin synthetic document versions and acceptable evidence anchors in each case. For each generated step resolve the cited passage and inspect product, prerequisites and action. Use the following verdicts.

| Verdict | Evidence standard |
| --- | --- |
| Supported | The passage supports the entire recommendation in context. |
| Contradicted | The passage conflicts with the recommendation. |
| Insufficient | The evidence is missing, incomplete or inapplicable. This includes absent citations. |

Record step index, stable anchor, verdict and reason code. Report supported steps divided by all substantive steps separately from citation validity. Retain synthetic answer steps in a restricted review fixture keyed by run and case for repeat review.

**Traces.** Export only case-local aliases, transitions, ordered tool-call history (tool name and status), policy decisions, approval and revision references, outcomes, latency, available token counts and estimated model costs. Estimate cost using reported usage and the configured rates for the model used. Record the rates with the run configuration. Mark cost as unavailable for calls without usage or pricing and report that coverage alongside case and run totals. Exclude raw prompts, excerpts, arguments, tool results, identities and secrets.

**Release evidence.** AC-09 requires passing deterministic and mocked suites and zero observed unauthorized disclosures, unauthorized changes or duplicate fulfillments. Retain case-level outcomes and denominators by split and execution mode. See [AC-09](requirements.md#9-acceptance-criteria) and [T18–T20](implementation-plan.md#evaluation-and-release).

## 7. Local development and AWS

The Application Load Balancer (ALB) routes browser traffic to the frontend and API. Amazon Elastic Container Service (ECS) runs the application containers on Fargate. Elastic Container Registry (ECR) stores their images, and Relational Database Service (RDS) hosts PostgreSQL. An Availability Zone (AZ) is a separate AWS location within a region. The proposed deployment uses one task per service and a single-AZ database for the demo, so brief outages are possible during restarts.

```mermaid
flowchart LR
    U[Browser] -->|HTTPS| L[Public ALB across two AZs]
    L -->|Default| W[Next.js Fargate service]
    L -->|API path| A[FastAPI Fargate service]
    A -->|TLS on 5432| D[(Private RDS PostgreSQL)]
    A -->|HTTPS via internet gateway| O[OpenAI]
    E[ECR] --> W
    E --> A
    S[Secrets Manager] --> A
    W --> C[CloudWatch Logs]
    A --> C
```

### Local parity

Pin Linux x86-64 throughout (linux/amd64 in Mac Compose and image builds, X86_64/Linux on Fargate). Allow emulation on Apple Silicon. Compose runs web, API and PostgreSQL with pgvector and a named volume. Package Next.js standalone output with public and static assets. [Next.js standalone builds](https://nextjs.org/docs/app/api-reference/config/next-config-js/output)

Next.js rewrites relative /api requests to the API service on the Compose network. Bind development ports to localhost. Use untracked runtime secrets.

Use a dedicated one-off initialization task for extension setup, application migrations, saver migrations and runtime grants. Run synthetic seed and ingestion explicitly. Normal startup checks readiness with runtime privileges only.

### Images and initialization

Build web and API images, push versioned tags to private ECR repositories and deploy by digest. Choose a region and RDS PostgreSQL version supporting the required vector extension. Run the same dedicated task against RDS with initialization credentials. Verify vector dimensions and run model probes separately before release. [RDS PostgreSQL extension matrix](https://docs.aws.amazon.com/AmazonRDS/latest/PostgreSQLReleaseNotes/postgresql-extensions.html)

### Network

Place the internet-facing ALB in two public subnets in different AZs. For a short demo, run one task per Fargate service in those subnets with public IPs and a default route to the internet gateway. This permits HTTPS egress to OpenAI, ECR and AWS service endpoints without a network address translation (NAT) gateway.

Permit inbound task traffic only from the ALB security group on 3000 (web) or 8000 (API). Permit task HTTPS egress, DNS resolution within the virtual private cloud (VPC) and API-to-database traffic.

RDS uses a private DB subnet group across two AZs, no public address and no internet route. Its security group accepts 5432 only from the API/initialization security group. Use the RDS endpoint hostname, trusted RDS certificate authority (CA) bundle and sslmode=verify-full for application, PostgresSaver, lock and initialization connections. [RDS TLS verification](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/PostgreSQL.Concepts.General.SSL.html) [ECS outbound network patterns](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/networking-outbound.html)

### Traffic and health

For early smoke tests without a certificate, allow HTTP GET only on exact /health, /api/health/live and /api/health/ready paths. Use a fixed 403 for every other request and disable application routes in this test mode. Send no credentials.

For final deployment use trusted HTTPS on 443 and redirect port 80 to HTTPS only. Match /api and /api/* to the API target group with the prefix preserved. Send all other paths to Next.js. Browser calls stay same-origin.

The temporary Seoul demo uses the opt-in `DemoHttp` mode with the same routing on port 80. This mode exposes synthetic workflows over unencrypted HTTP and uses a session cookie without the `Secure` flag. The HTTPS release requirement remains open. See the [deployment runbook](../deploy/README.md#5-verify-routing-and-deployment-mode).

Each service has its own IP target group for Fargate awsvpc networking. ALB probes /api/health/ready and a lightweight Next.js /health handler independent of rendering and authentication. ECS container probes hit loopback /api/health/live and /health. Start with 30 s intervals, 5 s timeout, two failed probes and a 60 s startup grace period. [ECS Application Load Balancer configuration](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/alb.html)

### Trusted HTTPS prerequisite

Obtain a controlled domain or subdomain, DNS access and an issued AWS Certificate Manager (ACM) public certificate in the ALB region covering that hostname. Complete certificate validation and point a DNS alias or subdomain CNAME to the ALB. Attach the certificate to the HTTPS listener. Domain ownership, DNS delegation and certificate availability are unresolved. The generated ALB hostname alone does not establish trust for the intended domain. [ALB certificate requirements](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/https-listener-certificates.html)

### Secrets, sizing and cost

Inject backend credentials from Secrets Manager using a narrowly scoped ECS execution role for secret reads, image pulls and log delivery. Give runtime tasks only required permissions. Redeploy after secret rotation.

Start with one task each (0.5 vCPU and 1 GiB web, 0.5 vCPU and 2 GiB API) and encrypted single-AZ RDS. Verify CPU, peak memory, database connections and probe latency at startup and during concurrent turns before resizing. [Fargate task sizes](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-cpu-memory-error.html)

Use seven-day CloudWatch log retention and a budget alert. Keep deployed resources available until the operator explicitly authorizes teardown.

## 8. Proposed repository layout

```text
backend/
  app/
    api/             FastAPI routes, session dependencies and public DTOs
    ai/              Graph, nodes, typed contracts, tool dispatcher and prompts
    retrieval/       Ingestion, evidence search and citation lookup
    services/        Authorization, revisions, approvals, fulfillment and recovery
    db/              ORM records, transaction helpers and initialization task
    config.py        Validated service settings and model configuration
    main.py          App assembly, health and reconciliation loop
  migrations/
  tests/             Unit and mocked integration suites
frontend/
  app/               Sign-in, conversations and role-specific ticket views
  components/        Shared forms, citations and timeline
data/                Synthetic seeds and versioned knowledge documents
eval/                Development and held-out cases, runner and score reports
deploy/              ECS configuration for the two images
compose.yaml
docs/
```

## 9. Decisions, assumptions and open risks

The MVP assumes one conversation per intake, a curated employee-readable corpus, an active roster of Support Users and department-based access rules. A single backend replica and single-AZ database keep deployment small. Restarts can interrupt service briefly. Durable checkpoints, transaction receipts and recovery checks protect work across those interruptions.

| Stage | Outstanding verification |
| --- | --- |
| Deployment preparation | Confirm AWS account permissions, region, quotas, task sizes and RDS extension availability. Check OpenAI model access, pricing and budget. |
| Public application access | Confirm domain control, DNS access and trusted certificate issuance. The initial health-only test can precede HTTPS setup under [traffic and health](#traffic-and-health). |
| Sign-off | Measure citation support on held-out cases and test crash recovery with the pinned saver. |

The [implementation prerequisites](implementation-plan.md#assumptions-and-unresolved-prerequisites) identify the affected tasks. Longer-term hardening options include multi-AZ availability, private application subnets with managed egress, centralized identity, distributed rate limiting, stronger retention controls and operational alerting.
