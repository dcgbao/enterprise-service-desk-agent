CREATE TABLE users (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    login TEXT NOT NULL,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    active BOOLEAN NOT NULL,
    department TEXT NOT NULL,
    manager_id UUID,
    PRIMARY KEY (id),
    CHECK (login = lower(btrim(login)) AND login <> ''),
    CHECK (manager_id <> id),
    UNIQUE (login),
    FOREIGN KEY(manager_id) REFERENCES users (id)
);

CREATE TABLE command_receipts (
    principal_key TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    input_digest TEXT NOT NULL,
    resource_id UUID NOT NULL,
    http_status INTEGER NOT NULL,
    response_snapshot JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (principal_key, operation, idempotency_key),
    CHECK (http_status BETWEEN 100 AND 599),
    CHECK (jsonb_typeof(response_snapshot) = 'object'),
    CHECK (response_snapshot - ARRAY['resource_id', 'conversation_id', 'turn_id', 'message_id',
          'ticket_id', 'approval_id', 'revision', 'rev', 'version', 'draft_version',
          'ticket_version', 'result_code'] = '{}'::jsonb),
    CHECK (NOT jsonb_path_exists(response_snapshot, '$.* ? (@.type() == "object" || @.type() == "array")'))
);

CREATE TABLE equipment_items (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    normalized_name TEXT NOT NULL,
    active BOOLEAN NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (normalized_name)
);

CREATE TABLE kb_documents (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    slug TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    audience TEXT NOT NULL,
    active BOOLEAN NOT NULL,
    content_hash TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (slug, version),
    CHECK (version >= 1 AND audience = 'employees')
);

CREATE UNIQUE INDEX uq_kb_active_slug ON kb_documents (slug) WHERE active;

CREATE TABLE daily_model_usage (
    usage_date DATE NOT NULL,
    reserved NUMERIC(20, 10) DEFAULT '0' NOT NULL,
    spent NUMERIC(20, 10) DEFAULT '0' NOT NULL,
    PRIMARY KEY (usage_date),
    CHECK (reserved >= 0 AND spent >= 0)
);

CREATE TABLE user_roles (
    user_id UUID NOT NULL,
    role TEXT NOT NULL,
    PRIMARY KEY (user_id, role),
    CHECK (role IN ('requester', 'support', 'approver')),
    FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE sessions (
    token_digest TEXT NOT NULL,
    user_id UUID NOT NULL,
    csrf_secret TEXT NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (token_digest),
    FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_sessions_expires_at ON sessions (expires_at);

CREATE TABLE applications (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    name TEXT NOT NULL,
    active BOOLEAN NOT NULL,
    owner_id UUID,
    PRIMARY KEY (id),
    UNIQUE (name),
    FOREIGN KEY(owner_id) REFERENCES users (id)
);

CREATE TABLE conversations (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    requester_id UUID NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    next_sequence INTEGER DEFAULT '1' NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (id, requester_id),
    CHECK (next_sequence >= 1),
    FOREIGN KEY(requester_id) REFERENCES users (id)
);

CREATE INDEX ix_conversations_requester_created ON conversations (requester_id, created_at);

CREATE TABLE assets (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    asset_tag TEXT NOT NULL,
    item_id UUID NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (id, item_id),
    UNIQUE (asset_tag),
    FOREIGN KEY(item_id) REFERENCES equipment_items (id)
);

CREATE INDEX ix_assets_item_id ON assets (item_id, id);

CREATE TABLE kb_chunks (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    document_id UUID NOT NULL,
    ordinal INTEGER NOT NULL,
    section TEXT NOT NULL,
    text TEXT NOT NULL,
    embedding VECTOR(1536) NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (document_id, ordinal),
    FOREIGN KEY(document_id) REFERENCES kb_documents (id)
);

CREATE TABLE access_rules (
    app_id UUID NOT NULL,
    level TEXT NOT NULL,
    department TEXT NOT NULL,
    PRIMARY KEY (app_id, level, department),
    CHECK (level IN ('read_only', 'edit')),
    FOREIGN KEY(app_id) REFERENCES applications (id)
);

CREATE TABLE intake_turns (
    conversation_id UUID NOT NULL,
    turn_id UUID NOT NULL,
    deadline_at TIMESTAMP WITH TIME ZONE NOT NULL,
    provider_attempts INTEGER DEFAULT '0' NOT NULL,
    retries_used INTEGER DEFAULT '0' NOT NULL,
    graph_steps INTEGER DEFAULT '0' NOT NULL,
    outcome TEXT,
    PRIMARY KEY (conversation_id, turn_id),
    CHECK (provider_attempts >= 0 AND retries_used >= 0 AND graph_steps >= 0),
    FOREIGN KEY(conversation_id) REFERENCES conversations (id)
);

CREATE TABLE intake_drafts (
    conversation_id UUID NOT NULL,
    version INTEGER NOT NULL,
    phase TEXT NOT NULL,
    validated_fields JSONB NOT NULL,
    missing_fields JSONB NOT NULL,
    evidence_refs JSONB NOT NULL,
    turn_id UUID NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (conversation_id, version),
    FOREIGN KEY(conversation_id, turn_id) REFERENCES intake_turns (conversation_id, turn_id),
    CHECK (version >= 1),
    CHECK (phase IN ('collecting', 'ready_to_submit', 'ready_to_escalate', 'submitted', 'closed')),
    CHECK (jsonb_typeof(validated_fields) = 'object'),
    CHECK (jsonb_typeof(missing_fields) = 'array'),
    CHECK (jsonb_typeof(evidence_refs) = 'array'),
    FOREIGN KEY(conversation_id) REFERENCES conversations (id)
);

CREATE TABLE messages (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    conversation_id UUID NOT NULL,
    turn_id UUID NOT NULL,
    position INTEGER NOT NULL,
    sequence INTEGER NOT NULL,
    speaker TEXT NOT NULL,
    display_text TEXT NOT NULL,
    citations JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(conversation_id, turn_id) REFERENCES intake_turns (conversation_id, turn_id),
    UNIQUE (conversation_id, turn_id, position),
    UNIQUE (conversation_id, sequence),
    CHECK (position >= 0 AND sequence >= 1),
    CHECK (speaker IN ('requester', 'agent', 'system')),
    CHECK (jsonb_typeof(citations) = 'array'),
    FOREIGN KEY(conversation_id) REFERENCES conversations (id)
);

CREATE TABLE tickets (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    requester_id UUID NOT NULL,
    conversation_id UUID,
    draft_version INTEGER,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    current_rev INTEGER NOT NULL,
    version INTEGER NOT NULL,
    support_id UUID,
    fulfillment_started_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (id, category),
    UNIQUE (id, requester_id),
    FOREIGN KEY(conversation_id, requester_id) REFERENCES conversations (id, requester_id),
    FOREIGN KEY(conversation_id, draft_version) REFERENCES intake_drafts (conversation_id, version) MATCH FULL,
    CHECK (support_id <> requester_id),
    CHECK (version >= 1),
    CHECK (category IN ('software', 'equipment', 'access')),
    CHECK (status IN ('Open', 'Pending approval', 'Approved', 'In progress', 'Needs attention', 'Resolved', 'Rejected', 'Fulfilled', 'Failed')),
    FOREIGN KEY(requester_id) REFERENCES users (id),
    UNIQUE (conversation_id),
    FOREIGN KEY(support_id) REFERENCES users (id)
);

CREATE INDEX ix_tickets_requester_updated ON tickets (requester_id, updated_at);

CREATE INDEX ix_tickets_support_status ON tickets (support_id, status);

CREATE TABLE revisions (
    ticket_id UUID NOT NULL,
    rev INTEGER NOT NULL,
    category TEXT NOT NULL,
    author_id UUID NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    reported_impact TEXT,
    reported_urgency TEXT,
    priority_evidence TEXT,
    policy_version TEXT NOT NULL,
    priority TEXT NOT NULL,
    response_due_at TIMESTAMP WITH TIME ZONE NOT NULL,
    disposition_due_at TIMESTAMP WITH TIME ZONE NOT NULL,
    product TEXT,
    symptoms TEXT,
    environment TEXT,
    attempted_steps JSONB,
    source_ids JSONB,
    item_id UUID,
    quantity INTEGER,
    justification TEXT,
    app_id UUID,
    level TEXT,
    PRIMARY KEY (ticket_id, rev),
    FOREIGN KEY(ticket_id, category) REFERENCES tickets (id, category),
    UNIQUE (ticket_id, rev, item_id),
    UNIQUE (ticket_id, rev, app_id, level),
    CHECK (rev >= 1),
    CHECK (reported_impact IN ('individual', 'team', 'organization')),
    CHECK (reported_urgency IN ('blocked', 'degraded', 'routine')),
    CHECK (priority IN ('P1', 'P2', 'P3', 'P4')),
    CHECK (level IN ('read_only', 'edit')),
    CHECK (quantity BETWEEN 1 AND 5),
    CONSTRAINT revision_details CHECK (
            CASE WHEN category = 'software' THEN
                product IS NOT NULL AND symptoms IS NOT NULL
                AND attempted_steps IS NOT NULL AND jsonb_typeof(attempted_steps) = 'array'
                AND source_ids IS NOT NULL AND jsonb_typeof(source_ids) = 'array'
                AND justification IS NULL
            ELSE
                num_nonnulls(product, symptoms, environment, attempted_steps, source_ids) = 0
                AND justification IS NOT NULL AND justification ~ '[^[:space:]]'
            END
        ),
    CHECK ((category = 'equipment') = (item_id IS NOT NULL)),
    CHECK ((category = 'equipment') = (quantity IS NOT NULL)),
    CHECK ((category = 'access') = (app_id IS NOT NULL)),
    CHECK ((category = 'access') = (level IS NOT NULL)),
    FOREIGN KEY(author_id) REFERENCES users (id),
    FOREIGN KEY(item_id) REFERENCES equipment_items (id),
    FOREIGN KEY(app_id) REFERENCES applications (id)
);

CREATE TABLE approvals (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    ticket_id UUID NOT NULL,
    rev INTEGER NOT NULL,
    approver_id UUID NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    decided_at TIMESTAMP WITH TIME ZONE,
    invalidated_at TIMESTAMP WITH TIME ZONE,
    workflow_consumed_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (id),
    FOREIGN KEY(ticket_id, rev) REFERENCES revisions (ticket_id, rev),
    CHECK (decision IN ('pending', 'approved', 'rejected')),
    CHECK ((decision = 'pending') = (decided_at IS NULL)),
    CHECK (decision <> 'rejected' OR (reason IS NOT NULL AND reason ~ '[^[:space:]]')),
    FOREIGN KEY(approver_id) REFERENCES users (id)
);

CREATE INDEX ix_approvals_current ON approvals (approver_id, decision) WHERE invalidated_at IS NULL;

CREATE UNIQUE INDEX uq_approvals_current ON approvals (ticket_id) WHERE invalidated_at IS NULL;

CREATE TABLE ticket_events (
    id UUID DEFAULT gen_random_uuid() NOT NULL,
    ticket_id UUID NOT NULL,
    rev INTEGER NOT NULL,
    actor_id UUID,
    action TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    public_note TEXT,
    audit_details JSONB NOT NULL,
    correlation_id UUID NOT NULL,
    occurred_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(ticket_id, rev) REFERENCES revisions (ticket_id, rev),
    CHECK (from_status IN ('Open', 'Pending approval', 'Approved', 'In progress', 'Needs attention', 'Resolved', 'Rejected', 'Fulfilled', 'Failed')),
    CHECK (to_status IN ('Open', 'Pending approval', 'Approved', 'In progress', 'Needs attention', 'Resolved', 'Rejected', 'Fulfilled', 'Failed')),
    CHECK (action IN ('created', 'revised', 'assigned', 'approval_requested', 'approved', 'rejected', 'invalidated', 'rerouted', 'started', 'work_recorded', 'resolved', 'fulfillment_attempted', 'fulfilled', 'needs_attention', 'reconciled', 'retried', 'failed')),
    FOREIGN KEY(actor_id) REFERENCES users (id)
);

CREATE INDEX ix_ticket_events_order ON ticket_events (ticket_id, occurred_at, id);

CREATE TABLE equipment_allocations (
    asset_id UUID NOT NULL,
    item_id UUID NOT NULL,
    requester_id UUID NOT NULL,
    ticket_id UUID NOT NULL,
    rev INTEGER NOT NULL,
    allocated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (asset_id),
    FOREIGN KEY(asset_id, item_id) REFERENCES assets (id, item_id),
    FOREIGN KEY(ticket_id, rev, item_id) REFERENCES revisions (ticket_id, rev, item_id),
    FOREIGN KEY(ticket_id, requester_id) REFERENCES tickets (id, requester_id)
);

CREATE INDEX ix_equipment_allocations_requester_id ON equipment_allocations (requester_id);

CREATE INDEX ix_allocations_revision ON equipment_allocations (ticket_id, rev);

CREATE TABLE access_grants (
    ticket_id UUID NOT NULL,
    rev INTEGER NOT NULL,
    requester_id UUID NOT NULL,
    app_id UUID NOT NULL,
    level TEXT NOT NULL,
    granted_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (ticket_id),
    FOREIGN KEY(ticket_id, requester_id) REFERENCES tickets (id, requester_id),
    FOREIGN KEY(ticket_id, rev, app_id, level) REFERENCES revisions (ticket_id, rev, app_id, level),
    UNIQUE (requester_id, app_id, level)
);

ALTER TABLE tickets ADD CONSTRAINT fk_ticket_current_revision FOREIGN KEY(id, current_rev) REFERENCES revisions (ticket_id, rev) DEFERRABLE INITIALLY DEFERRED;

-- Only the owner running synthetic seeds can omit a confirmed draft.
CREATE FUNCTION require_ticket_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_user = 'desk_runtime' AND NEW.conversation_id IS NULL THEN
        RAISE EXCEPTION 'A submitted ticket requires a draft' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER require_submission_source BEFORE INSERT ON tickets
    FOR EACH ROW EXECUTE FUNCTION require_ticket_source();

CREATE FUNCTION protect_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Ticket revisions are immutable' USING ERRCODE = '23514';
END;
$$;

CREATE TRIGGER immutable_revision BEFORE UPDATE OR DELETE ON revisions
    FOR EACH ROW EXECUTE FUNCTION protect_revision();

CREATE FUNCTION protect_approval() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.id, NEW.ticket_id, NEW.rev, NEW.approver_id)
           IS DISTINCT FROM (OLD.id, OLD.ticket_id, OLD.rev, OLD.approver_id)
       OR (OLD.invalidated_at IS NOT NULL AND NEW IS DISTINCT FROM OLD)
       OR ((OLD.decision <> 'pending' OR NEW.invalidated_at IS NOT NULL)
           AND (NEW.decision, NEW.reason, NEW.decided_at)
           IS DISTINCT FROM (OLD.decision, OLD.reason, OLD.decided_at))
    THEN
        RAISE EXCEPTION 'Approval identity and history are immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER immutable_approval_history BEFORE UPDATE ON approvals
    FOR EACH ROW EXECUTE FUNCTION protect_approval();
