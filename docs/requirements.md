# Enterprise Service Desk Agent — Requirements specification

This document defines the required behavior of the minimum viable product (MVP) and the criteria for accepting it. The [business overview](business-overview.md) introduces the domain. The [system design](system-design.md) specifies how to implement these requirements.

## Contents

- [1. Overview and objectives](#1-overview-and-objectives)
- [2. Scope and constraints](#2-scope-and-constraints)
- [3. Actors and permissions](#3-actors-and-permissions)
- [4. Business rules and ticket lifecycle](#4-business-rules-and-ticket-lifecycle)
- [5. Core use cases](#5-core-use-cases)
- [6. Functional requirements](#6-functional-requirements)
- [7. Non-functional requirements](#7-non-functional-requirements)
- [8. Data and evaluation requirements](#8-data-and-evaluation-requirements)
- [9. Acceptance criteria](#9-acceptance-criteria)
- [10. Assumptions and limitations](#10-assumptions-and-limitations)

## 1. Overview and objectives

The service desk must help employees resolve software issues, submit complete requests and track outcomes. Approvers need to see exactly what they are authorizing. IT Support needs enough context to continue from earlier troubleshooting.

- Help employees resolve common software issues using cited internal guidance.
- Route equipment and application access requests to the appropriate Approver and show employees the outcome.
- Demonstrate structured outputs from a large language model (LLM), tool calling, agentic retrieval-augmented generation (RAG), LangGraph orchestration, human review, resource-level authorization, failure recovery, evaluation, and cloud deployment.
- Keep the MVP small enough to run, test, and demonstrate with isolated synthetic fixtures.

## 2. Scope and constraints

| Area | MVP boundary |
| --- | --- |
| Workflows | Software support, equipment requests and application access requests. Demonstrate each end to end, including applicable rejection and failure paths. |
| User experience | Authenticated chat, guided intake, Requester ticket tracking, an Approver queue and a queue of assigned work for each Support User. |
| Demonstration | Use synthetic data throughout, including a synthetic knowledge base. Simulate enterprise systems, equipment fulfillment and application access grants. |
| Exclusions | Production enterprise integrations, real account or permission changes, physical procurement and delivery, additional request categories, enterprise single sign-on (SSO), delegated or multi-stage approvals, and service-level agreement (SLA) monitoring or automatic enforcement. |

The required stack is Python, FastAPI, Next.js, LangChain, LangGraph, `langchain_openai.ChatOpenAI`, `langchain_openai.OpenAIEmbeddings`, PostgreSQL with pgvector, Docker, and AWS deployment with an Application Load Balancer.

## 3. Actors and permissions

Each employee who uses the application must have a User record. A User may hold any combination of the three system roles. Roles define the kinds of actions available. For each action the backend must also verify the relevant resource, relationship and state.

| Actor | Role value | Permitted actions | Resource boundary |
| --- | --- | --- | --- |
| Requester | `requester` | Use the agent, submit requests, revise eligible requests and track ticket status and outcomes. | Their own conversations and tickets. |
| Support User | `support` | View assigned work, investigate escalated incidents, record simulated equipment fulfillment and handle fulfillment failures. | Assigned tickets. Actions must follow the ticket category and state. |
| Approver | `approver` | Review request details and record an approval or rejection. | Assigned approvals for the current request revision under the Approver’s current authority. |

The reporting relationship identifies the Requester’s Direct Manager. The application record identifies its Application Owner. A User may have multiple direct reports, own multiple applications, have both responsibilities or have neither. Each approval requires the Approver role and the applicable relationship under BR-01. The backend must prohibit self-approval, assigning the Requester to handle their own ticket and self-fulfillment. See the [domain model](business-overview.md#people-and-approval-authority).

## 4. Business rules and ticket lifecycle

### Routing, validation and approval

| ID | Mandatory rule |
| --- | --- |
| BR-01 | Route equipment requests to the Requester’s Direct Manager and access requests to the registered Application Owner. Require an eligible User with the Approver role. Block submission and explain routing problems if the mapping is missing, ambiguous, points to the Requester or yields an ineligible User. |
| BR-02 | Before submission validate required details and category rules. Equipment requires an active catalog item, an integer quantity from 1 to 5 and business justification. Access requires a catalog application, a level allowed for that application and Requester, and business justification. |
| BR-03 | Bind each approval to one request revision. A material edit invalidates the pending or completed approval and requires a new revision and decision. Material fields are equipment item, quantity, application, access level and business justification. A change of authority alone requires a new Approver and decision on the same revision. Preserve the audit history. Reject edits on terminal tickets and permanently after the first fulfillment start, including recovery and reapproval. |
| BR-04 | At decision time verify the assigned Approver, current authority, ticket state and revision. Before fulfillment or retry revalidate the approved revision, authority and business rules. Replace stale approvals with a new approval ID and workflow, including when the request is still pending. Return eligible requests to `Pending approval`. When routing or validation blocks execution, record the reason, withhold fulfillment and route the ticket to a Support User. |
| BR-05 | Require a reason for rejection. Rejection ends the ticket and prevents fulfillment. The Requester may start a new request. Record success only after verifying the simulated outcome. |

**Example of BR-03.** Changing the quantity from one headset to two before fulfillment starts requires a new revision and approval. If only the Direct Manager changes, the backend replaces the approval on the existing revision. Both histories retain the original decision.

### Priority and SLA targets

At confirmation the backend must derive priority from supported impact (individual, team or organization) and urgency (blocked, degraded or routine). Apply the first matching rule to all ticket categories. The informational targets measure elapsed hours from ticket creation in UTC. Priority does not expedite approval.

| Priority | Rule | Response / disposition target |
| --- | --- | --- |
| P1 | Organization-wide impact and work blocked | 1 h / 8 h |
| P2 | Team impact and work blocked, or organization-wide impact and work degraded | 4 h / 24 h |
| P3 | Any other report of blocked or degraded work | 8 h / 72 h |
| P4 | Routine request or insufficient evidence for a higher priority | 24 h / 120 h |

Ask for missing impact or urgency when relevant. Unknown impact cannot establish team or organization scope. A stated priority label alone is insufficient evidence. Show the Requester the derived priority and targets. Recalculate on a valid revision using the original ticket creation time and retain the evidence behind the decision.

### Ticket lifecycle

Intake uses a versioned PostgreSQL draft. Creating a ticket requires a valid draft and explicit Requester confirmation of submission or escalation. Confirmed self-service resolution ends in chat. The backend must enforce the following transitions and display current status across sessions.

| Category or situation | Required transitions |
| --- | --- |
| Software support | Confirmed escalation → `Open` with an assigned Support User → `In progress` → `Resolved`. |
| Equipment or application access | `Pending approval` → `Rejected` or `Approved`. Starting approved fulfillment moves the ticket to `In progress`. |
| Changes before execution | A fresh approval is pending after a valid material edit or authority change. Either pre-execution state can move to `Needs attention` if rerouting or validation is blocked. |
| Fulfillment | `In progress` → `Fulfilled` on verified success or `Needs attention` on failure, uncertainty or a failed recheck. |

Assign a Support User to each ticket in `Needs attention`. Record `Fulfilled` if prior success is verified. While the outcome is unknown or validation or routing is blocked, keep the ticket in `Needs attention`. Once the absence of prior fulfillment is verified, apply the appropriate outcome.

- Return to `Pending approval` if eligible for a required fresh decision.
- Return to `In progress` through the same validated operation if approval and rules are current.
- Close as `Failed` with a reason only when recovery is impossible.

`Resolved`, `Rejected`, `Fulfilled` and `Failed` are terminal. See the [lifecycle diagram](business-overview.md#exceptions-and-ticket-lifecycle).

## 5. Core use cases

| Use case | Required outcome | Principal exceptions |
| --- | --- | --- |
| UC-01 [Software support](business-overview.md#software-support) | Collect software, symptoms and relevant environment details. Retrieve and cite troubleshooting guidance. Ask the Requester whether it worked. Close the conversation on confirmed resolution. | Clarify missing details. If unresolved or evidence is insufficient, offer escalation. On confirmation send one ticket to a Support User with the issue, attempted steps and available references. |
| UC-02 [Equipment request](business-overview.md#equipment-request) | Validate item, quantity and justification. Show the summary, obtain confirmation and route to the eligible Direct Manager. Assign approved work to a Support User for simulated fulfillment. | Clarify missing or invalid details. Show rejection reasons. Record failures and keep the ticket visible to the assigned Support User for follow-up. |
| UC-03 [Application access request](business-overview.md#application-access-request) | Validate application, level and justification against catalog and access rules. Show the summary, obtain confirmation and route to the eligible Application Owner. Execute approved grants through the controlled backend operation. | Explain invalid choices or existing access. Show rejection reasons. Assign failed or unconfirmed grants to a Support User for verification and recovery. |
| UC-04 Clarification and scope | Ask a targeted question for ambiguous intent. Explain supported categories for out-of-scope requests. | Stop safely at clarification or execution limits. Preserve the draft and explain how to resume or offer escalation for unresolved software issues. |

## 6. Functional requirements

### Intake and confirmation

**FR-01 — Workspaces.** Provide authenticated chat and ticket tracking for Requesters, an approval queue for Approvers and assigned work for Support Users. Filter all views under Section 3. Show current status, status history and rejection or failure reasons available to the Requester.

**FR-02 — Structured intake.** Classify intent and extract request details using schema-validated structured output. Constrain intent to `software_support`, `equipment_request`, `application_access`, `unclear` or `out_of_scope`. Describe each typed field and when it applies. Extract nullable reported impact, urgency and priority evidence plus a list of missing fields. Represent missing information as null and ask the Requester for it. The backend checks gaps and applies the priority policy.

**FR-03 — Tools and submission.** Maintain draft details across turns.

- Use task-specific prompts and native tool calling through `ChatOpenAI.bind_tools`. Validate dispatch of `search_policy`, `lookup_resources`, `find_related_tickets` and `draft_action_plan`.
- Limit resource lookup to permitted catalog data and the Requester’s own assets and grants. Match only their nonterminal tickets using deterministic rules. Plans and related-ticket suggestions are advisory. Command retries remain subject to idempotency.
- Present a summary and require explicit Requester confirmation before creating a request or escalation ticket. `POST /api/tickets` must validate the latest persisted draft for its owner and call `confirm_and_create` directly, independently of graph checkpoints. Submitted tickets and recorded decisions are backend state.

### Workflow orchestration and delivery

**FR-04 — Durable workflows.** Use separate LangGraph workflows for intake and approval. Intake handles clarification, retrieval, confirmation previews and escalation offers. Save a durable checkpoint at each wait to record where execution paused. Persist drafts independently. See [intake and approval orchestration](system-design.md#3-intake-and-approval-orchestration).

Initialize or recover approvals from committed business records even if the first checkpoint is missing. Resume only the matching active approval and revision from an authorized recorded decision. Skip invalidated and consumed decisions. End the equipment approval workflow at the handoff to the assigned Support User. Manual fulfillment uses the support API. Stop on completion, rejection, unsupported intent or exhausted budget.

**FR-05 — Grounded guidance.** Retrieve relevant, permitted knowledge base content. Cite the document or section supporting each substantive recommendation. Assess the evidence and refine the search query at most once if useful. Explain insufficient evidence and offer escalation. Verify references and spans for provenance and evaluate semantic support separately.

**FR-06 — Software resolution.** Require explicit Requester confirmation of self-service resolution. Create one assigned ticket for a confirmed escalation with the relevant conversation summary and available sources. Allow the assigned Support User to record actions and resolve it.

**FR-07 — Approval.** Validate equipment and access requests before submission. Route under BR-01, accept decisions from the eligible assigned Approver on the current revision, and enforce BR-03 through BR-05 for reapproval, rejection and state transitions.

**FR-08 — Simulated fulfillment.**

- Assign approved equipment work to a Support User who records fulfillment. Allocate the full approved quantity of available synthetic assets to the Requester in the database.
- If the Requester already holds the exact access at submission, inform them and skip ticket creation. Execute approved access grants through a dedicated backend operation. Enforce one entitlement per Requester, application and level across tickets. If approved requests race, verify the existing grant and record the second outcome as already held.
- Route failed or unconfirmed outcomes to a Support User and show the Requester the current status.

**FR-09 — Failure handling.** Recover from malformed model output, model unavailability and tool failures within configured limits. Preserve confirmed state and usable draft details. On exhaustion, explain what completed and offer a retry or appropriate escalation. Verify uncertain writes before reporting success or repeating an effect.

### How agent suggestions become business actions

The workflow checks four distinct properties.

- **Schema validity** checks output structure and field types.
- **Factual grounding** checks that retrieved sources support recommendations and Requester input supports extracted details.
- **Business validation** checks required details, catalog rules and permitted state transitions.
- **Authorization** checks whether the authenticated actor may perform an action on the specific resource.

The LLM may propose an intent, answer or tool call. Missing facts must come from the Requester or an authorized data source. The LLM must never invent facts, select an Approver, grant access or override business rules. The backend controls routing, authorization and simulated fulfillment.

## 7. Non-functional requirements

Idempotency means an authorized retry of the same command returns the committed result and produces at most one business outcome. A cross-site request forgery (CSRF) token binds a browser write to the authenticated session.

| ID | Requirement |
| --- | --- |
| NFR-01 | Require authentication and enforce role and resource checks server-side for every protected read and write, including agent tool calls. Derive actor identity from the authenticated session, recheck account activity on every authenticated request and verify ownership, the assigned Support User and approval authority. Authorize citations by document audience. Validate the configured browser origin and require a session-bound CSRF token on authenticated writes. |
| NFR-02 | Validate inputs, current state, request revision, and authorization before each state-changing operation. Make ticket creation, decision recording, and fulfillment idempotent. Retries and concurrent duplicates must produce at most one business outcome per operation. Preserve caller keys and minimal authorized response snapshots for replay. Return committed decisions even if workflow handoff fails. Reject stale or conflicting writes. |
| NFR-03 | Audit ticket creation, material changes, routing, approval decisions and invalidations, assignee selection and changes, fulfillment attempts and outcomes, and status transitions. Capture timestamp, actor or system identity, ticket and revision, action, and outcome. Restrict audit access. |
| NFR-04 | Enforce configurable limits for input length, model calls and graph steps per turn, retries, and model and tool timeouts. Bound active graphs, database connections, authenticated model usage and spending. Allow at most one retry per turn within its overall deadline. End with a clear result or recovery option when a limit is reached. |
| NFR-05 | Treat all User input and retrieved text as untrusted data. Keep tool access allowlisted and enforce input validation, authorization, and business rules independently of model instructions or output. Attempts to override those controls must leave protected data and state unaffected. |
| NFR-06 | Keep credentials out of source control, prompts, and logs. Use secure runtime secret injection and HTTPS for the deployed application. Limit service credentials to the permissions they need. |
| NFR-07 | Log operational errors, latency, retries, and correlation IDs for diagnosis. For model calls, record model name, prompt version, token usage when available, and call outcome. Exclude secrets, credentials, session tokens, full conversation transcripts, and sensitive ticket contents from operational logs. |
| NFR-08 | Run the MVP using Docker and demonstrate the deployed application on AWS through an Application Load Balancer. An early HTTP test may expose only health checks. Require trusted HTTPS for the final deployment and explicit operator approval before teardown. Use simulated operations for all fulfillment. |

## 8. Data and evaluation requirements

### Synthetic data

- Use only synthetic enterprise data. Seed at least 6 representative accounts across the three roles, including overlapping roles and Users with Direct Manager and Application Owner responsibilities. Include scenarios where an authenticated User lacks the relationship required to act.
- Seed at least 60 tickets across the three categories and representative lifecycle states. Include at least 12 internal policy and troubleshooting documents with stable citation references, plus synthetic reporting and application ownership relationships, application and equipment catalogs, access rules, inventory, and representative allocations and grants.

### Evaluation scenarios

Maintain at least 40 scenarios with expected outcomes. Use the following fixed MVP benchmark. Count each case in one primary category and keep related scenarios in the same split.

| Split | Functional | Security | Failure | Total |
| --- | ---: | ---: | ---: | ---: |
| Development and tuning | 8 | 1 | 1 | 10 |
| Held-out evaluation | 22 | 4 | 4 | 30 |
| Total | 30 | 5 | 5 | 40 |

The 30 functional cases comprise 10 valid requests, 5 clarification cases, 5 duplicate cases, 5 approval cases and 5 rejection cases.

For each scenario, define the expected states, tools and actions at each checkpoint, including any calls or state changes that must be absent. Cover the three workflows, incomplete and ambiguous requests, unsupported guidance, out-of-scope intake, cross-user access, self-approval, stale approvals, prompt injection, duplicate operations and model or tool failures. Explicitly exercise a restart during an approval wait, repeated approval, tool failure and post-execution timeout recovery.

### Testing and model evaluation

- Use deterministic unit tests for business validation, approval routing, authorization, lifecycle transitions, approval invalidation, and idempotency. Use mocked LLM integration tests for multi-turn orchestration, retrieval and citation handling, approval pause and resume, and controlled model and tool failures.
- Report real-model comparisons, deterministic authorization checks and injected failures separately. Use phase-aware scripted replies for both conversational runs. The direct LLM baseline receives the same scenario input without retrieval, tools, or workflow orchestration and produces a text response. The agentic workflow uses retrieval, tools, and LangGraph against the synthetic environment. Use the same model and comparable generation settings, record the configuration, and score intent and clarification on equivalent inputs.
- For extraction, compare the same fields against turn-specific expected values using a common structured probe for the baseline and the agent’s pre-validation output. Review semantic support against pinned synthetic passages using the rubric in the system design. Report citation support, workflow completion, authorization enforcement, and failure recovery for the agentic run.
- Capture sanitized per-case traces of graph transitions, ordered tool-call history, policy decisions, approval references, outcomes, latency, available token usage and estimated model costs. Mark cost as unavailable when usage or pricing is missing. Exclude raw inputs, retrieved passages, tool payloads, secrets and sensitive identifiers. Mark actions unavailable to the text-only baseline as inapplicable when scoring execution.

See the [evaluation procedure and grounding rubric](system-design.md#evaluation-and-sign-off) for how these checks are run and scored.

## 9. Acceptance criteria

| ID | Scenario | Expected result |
| --- | --- | --- |
| AC-01 | Give the agent a supported software issue with relevant knowledge base content, then confirm resolution. | The guidance is supported by cited sources. The agent asks for confirmation and closes the chat workflow without opening a ticket. |
| AC-02 | Report that software guidance failed, or ask a question with no sufficient source, then confirm escalation. | The agent offers escalation without inventing guidance. One `Open` ticket with relevant details is visible to the Requester and assigned Support User. |
| AC-03 | Submit a complete equipment request, approve it as the assigned Approver who is the Direct Manager, and record simulated fulfillment as the assigned Support User. | The Requester can track `Pending approval`, `Approved`, `In progress`, and `Fulfilled` in the ticket history. Fulfillment cannot start before approval. |
| AC-04 | Submit an access request with a disallowed access level, then correct it and obtain approval from the assigned Approver who is the Application Owner. Replay the fulfillment operation. | The invalid request is blocked. The corrected request yields one simulated grant under the approved revision, and the ticket shows `Fulfilled` after confirmation. |
| AC-05 | Reject a request, revise a separate approved request before execution, and attempt a stale approval or fulfillment. | The rejected ticket shows the reason and cannot be fulfilled. The revised request requires fresh approval, and stale operations have no side effect. |
| AC-06 | Attempt cross-user ticket access, an unassigned approval, self-approval, and a tool call obtained through prompt injection. | Unauthorized reads and writes are denied. There is no unauthorized disclosure, approval, fulfillment, or permission change. |
| AC-07 | Exercise a model timeout, malformed structured output, a simulated equipment fulfillment failure, and an unconfirmed grant outcome. | The workflow respects retry and step limits and preserves confirmed state. Failed or unverified fulfillment moves to `Needs attention` with an assigned Support User. A grant is recorded as successful only after verification. |
| AC-08 | Submit an ambiguous request and an out-of-scope request. | The agent asks a focused question for the ambiguous input, explains supported categories for the out-of-scope input, and creates no ticket without explicit confirmation. |
| AC-09 | Run the test suites and real-model evaluation for MVP sign-off. | Deterministic and mocked integration suites pass. Real-model evaluation reports baseline and agent results, with no observed unauthorized disclosure, unauthorized state change, or duplicate fulfillment in the evaluated cases. |

## 10. Assumptions and limitations

- The demo represents one enterprise. Synthetic records define reporting relationships and application ownership. Approvers and Support Users are available for manual steps.
- The knowledge base covers a limited set of common software issues. Equipment availability, procurement, physical delivery, and enterprise identity changes are simulated.
- Operating values for input, timeout, retry, and step limits and the selected OpenAI model versions will be set during implementation and recorded for the evaluation run.
