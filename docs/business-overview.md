# Enterprise Service Desk Agent — Business overview

## Business problem and scope

Employees need a way to resolve common software problems, request equipment or application access, and see who is responsible for the next step. IT Support needs a record of what the employee has already tried. People authorizing requests need to know exactly what they are approving.

The proposed service desk combines guided chat with ticket tracking. The demonstration will use **synthetic data and simulated fulfillment**. The examples below illustrate expected behavior. The [implementation plan](implementation-plan.md) specifies the data to prepare and checks to run.

| Employee need | What starts the work | Who completes it |
| --- | --- | --- |
| [Software support](#software-support) | A description of the problem | The Requester confirms a self-service fix, or a Support User resolves an escalated ticket. |
| [Equipment request](#equipment-request) | A confirmed request for a catalog item | A Support User allocates equipment after approval. |
| [Application access request](#application-access-request) | A confirmed request for an allowed access level | The backend records a simulated grant after approval. |

## People and approval authority

### Users and organizational relationships

An **employee** is a person in the organization. A **User** is the application record for an employee who uses the service desk. One User can have several responsibilities and act in several roles.

- **Reporting relationship.** A User can report to a Direct Manager. The same manager can have multiple direct reports.
- **Application ownership.** An application can have an Application Owner. One User can own multiple applications.

For example, one employee may have no direct reports and own no applications. Another may manage several employees and own two applications. With the Requester role, either employee can request help. Whether either can decide a particular approval depends on their roles and the request.

### System actors and roles

| Actor | Role value | Responsibility |
| --- | --- | --- |
| Requester | `requester` | Describes a need, answers questions, confirms submissions and escalations, tracks their own tickets and reports whether guidance worked. |
| Support User | `support` | Investigates assigned tickets, records work and resolutions, fulfills approved equipment requests and investigates failed or uncertain outcomes. |
| Approver | `approver` | Reviews an assigned request revision and approves or rejects it within their current authority. Rejection requires a reason. |

IT Support is the organizational function. A Support User is the person authorized to perform that work on an assigned ticket.

```mermaid
flowchart LR
    U[User] -->|May hold| R[Requester]
    U -->|May hold| S[Support User]
    U -->|May hold| P[Approver]
    D[Another User] -->|Reports to this Direct Manager| U
    A[Application] -->|Has this Application Owner| U
```

### Approval authority

A role permits a class of actions. The backend checks who may act on each record. A Requester can see their own tickets. A Support User can work on tickets assigned to them. A User who holds both roles cannot serve as the Support User on their own request.

For equipment, the backend identifies the Requester’s Direct Manager. For application access, it identifies the Application Owner. Only an eligible User with the Approver role can decide, and only when assigned the current approval for that exact revision. Self-approval is prohibited. If routing fails at submission, the backend explains the problem and blocks submission. See the [authorization rules](requirements.md#3-actors-and-permissions).

## Business terms

| Term | Meaning |
| --- | --- |
| Conversation | The chat between the Requester and the agent, including questions, answers and cited guidance. |
| Intake draft | A versioned summary of the details collected so far. Editing it replaces the preview the Requester can confirm. |
| Ticket | A trackable record of submitted work, with a Requester, category, status and history. |
| Request revision | A fixed snapshot of submitted details. The first revision captures the confirmed draft. A material change creates a new revision on the same ticket. |
| Approval | A record of who may decide a particular revision and the decision they make. Replaced approvals remain in the history. |
| Fulfillment | Carrying out approved work. The demo records an equipment allocation or application access grant. |
| Escalation | Passing work to IT Support. A Requester can confirm escalation from chat. The backend also routes blocked or uncertain fulfillment for follow-up. |
| Service-level agreement (SLA) | Expectations for first response and final disposition. The demo displays target times based on the impact and urgency of the request. |

For example, a team blocked from working meets priority P2. Its targets are 4 hours for first response and 24 hours for final disposition, measured from ticket creation. The targets are informational. Approval rules still apply. See the [priority policy](requirements.md#priority-and-sla-targets).

## Software support

1. The Requester describes the software, symptoms and relevant environment. The agent asks for missing details and the draft records what is known.
2. The agent searches permitted guidance, refines the query once if useful and cites the sources for its recommendations.
3. If the Requester confirms the fix, the conversation ends without a ticket. If the steps fail or the evidence is insufficient, the agent offers escalation and shows a summary.
4. Confirmation creates one `Open` ticket and its first revision, including symptoms, attempted steps and available sources. The assigned Support User starts work, records progress and resolves the issue.

**Example.** A desktop application stops syncing. The Requester supplies an error message and tries a reconnect step from the cited guide. Syncing still fails. The Requester confirms escalation, and the assigned Support User sees the attempted step on the new ticket.

```mermaid
flowchart TD
    A[Requester describes software issue] --> B[Collect details and search guidance]
    B -->|Supported steps available| C[Show cited steps and ask if resolved]
    C -->|Requester confirms resolution| D[Close chat]
    B -->|Insufficient evidence| E[Offer escalation]
    C -->|Still unresolved| E
    E -->|Requester confirms| F[Open ticket and assign a Support User]
    E -->|Requester declines| D
    F --> G[Support User records work and resolves ticket]
```

## Equipment request

1. The Requester selects an active catalog item, gives a quantity from one to five whole units and explains the business need. The agent clarifies any gaps and shows the draft.
2. After confirmation and validation, the backend creates the ticket, first revision and pending approval for the eligible Direct Manager.
3. The assigned Approver reviews that revision. Approval moves the ticket to `Approved` and hands it to a Support User. Rejection closes it with a reason.
4. The assigned Support User starts and completes fulfillment. The backend rechecks approval and availability, records the full allocation and marks the ticket `Fulfilled` on verified success.

**Example.** A Requester needs two headsets for a shared workspace. If only one is available when the Support User tries to complete the request, the backend allocates neither headset and moves the ticket to `Needs attention`.

```mermaid
flowchart TD
    A[Collect item, quantity and business reason] --> B[Requester confirms preview]
    B --> C[Create ticket and pending approval for Direct Manager]
    C -->|Approver approves| D[Hand off to the assigned Support User]
    C -->|Approver rejects with reason| E[Close as Rejected]
    D --> F[Recheck approval and allocate equipment]
    F -->|Verified full allocation| G[Record Fulfilled]
    F -->|Failure or uncertainty| H[Move to Needs attention]
```

## Application access request

1. The Requester specifies the application, access level and business justification. The backend checks catalog and department rules. The agent clarifies missing or invalid details.
2. When the Requester confirms the preview, the backend checks for an existing entitlement, meaning a grant for that User, application and level. If already held, it reports the existing access and skips ticket creation.
3. For a valid new request, the backend creates a ticket, first revision and pending approval for the eligible Application Owner. The assigned Approver approves that revision or rejects it with a reason.
4. After approval, the backend rechecks eligibility and runs the simulated grant. Verified success completes the ticket. A Support User investigates failed or uncertain results.

**Example.** A Requester asks to edit reports. Department rules permit viewing only. The Requester corrects the draft and confirms it. The Approver reviews the request for read-only access on revision 1. If approved, the backend records a single grant for that level.

```mermaid
flowchart TD
    A[Collect application, level and business reason] --> B[Validate request and show preview]
    B --> C[Requester confirms]
    C -->|Exact access already held| D[Report existing access]
    C -->|Eligible submission| E[Create ticket and pending approval for Application Owner]
    E -->|Approver rejects with reason| F[Close as Rejected]
    E -->|Approver approves| G[Backend rechecks and runs simulated grant]
    G -->|Verified grant or already held| H[Record Fulfilled]
    G -->|Failure or uncertainty| I[Move to Needs attention]
```

## Exceptions and ticket lifecycle

Software tickets start at `Open`. Equipment and access tickets start at `Pending approval`. The final states are `Resolved`, `Rejected`, `Fulfilled` and `Failed`.

```mermaid
flowchart LR
    subgraph SW[Software support tickets]
        O[Open] --> SI[In progress] --> S[Resolved]
    end
    subgraph REQ[Equipment and application access tickets]
        P[Pending approval] -->|Rejected| R[Rejected]
        P -->|Approved| A[Approved]
        A -->|Start fulfillment| I[In progress]
        A -->|Fresh approval needed before start| P
        P -->|Routing or validation blocked| N[Needs attention]
        A -->|Routing or validation blocked| N
        I -->|Verified success| F[Fulfilled]
        I -->|Failure or uncertainty| N
        N -->|Verify prior success| F
        N -->|No prior effect and rules allow retry| I
        N -->|No prior effect and eligible for fresh approval| P
        N -->|No prior effect and unrecoverable| X[Failed]
    end
```

### Changes, duplicates and recovery

| Situation | Expected handling |
| --- | --- |
| Missing details or unclear intent | Ask a focused question and retain the draft. Explain the supported categories for an out-of-scope request. |
| Similar requests | The agent may point out a related nonterminal ticket belonging to the Requester. The suggestion leaves the records separate. |
| Retried command | An authorized retry with the same key and input returns the committed result. If two independently approved requests race to grant identical access, the second verifies the existing grant and records “already held”. |
| Change before fulfillment | A valid material edit invalidates the approval and creates a new revision for review. A change of authority alone requires a fresh approval on the same revision. If routing is blocked, the ticket moves to `Needs attention`. Edits are permanently blocked after fulfillment first starts and on terminal tickets. |
| Rejection | The reason stays in the ticket history. The Requester may start a new request. |
| Uncertain fulfillment | The assigned Support User verifies existing allocations or grants and the ticket history before any retry. Blocked or unknown outcomes stay in `Needs attention`. Only verified absence permits retry, fresh approval or closure as unrecoverable with a reason. |
| Interrupted conversation or decision | The last usable draft remains available. The agent can offer a retry or escalation where appropriate. The backend recovers committed tickets and decisions from saved records. |

## Who acts at each boundary

The **AI agent** interprets input, asks questions, searches permitted sources and proposes a plan. The **Requester** confirms the action, the **Approver** decides the assigned revision, and the **Support User** handles assigned work. The **backend** checks authority, validates business rules, calculates priority, controls fulfillment and records each outcome.

## Where to read next

- For binding rules and expected outcomes, read the [requirements](requirements.md#4-business-rules-and-ticket-lifecycle) and [acceptance criteria](requirements.md#9-acceptance-criteria).
- For how the application enforces those rules, see the [domain-to-database mapping](system-design.md#users-roles-and-authorization) and [workflow design](system-design.md#3-intake-and-approval-orchestration).
- For the first end-to-end build and its checks, follow the [equipment workflow in the implementation plan](implementation-plan.md#thin-vertical-slice).
