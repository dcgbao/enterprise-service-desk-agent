import assert from "node:assert/strict";
import test from "node:test";

import {
  ApiError,
  api,
  decideConversationSelection,
  defaultWorkspacePath,
  describeApiError,
  isApprovalDetail,
  isConversationStale,
  mergeConversationTurn,
  performVerifiedSignOut,
  shouldRefreshAfterTurn,
} from "../lib/api.ts";
import {
  FINAL_DISPOSITION_HELP,
  FINAL_DISPOSITION_LABEL,
  FIRST_RESPONSE_HELP,
  FIRST_RESPONSE_LABEL,
  SLA_SECTION_LABEL,
  deriveConversationTitle,
  formatAccessLevel,
  formatCategory,
  formatCitationChipLabel,
  formatDecision,
  formatDurationHours,
  formatFieldName,
  formatLocalTimestamp,
  formatPhase,
  formatPriority,
  formatPriorityDescription,
  formatRole,
  formatStatusTransition,
  formatTicketAction,
  formatTimelineAction,
  formatTimeZoneNote,
  formatUnresolvableCitationLabel,
  formatUtcTimestamp,
  getLocalTimeZoneLabel,
  isTerminalTicketStatus,
  parseCitationRef,
  priorityTone,
  statusTone,
} from "../lib/format.ts";

function jsonResponse(body, status = 200, extraHeaders = {}) {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: {
      ...(status === 204 ? {} : { "content-type": "application/json" }),
      ...extraHeaders,
    },
  });
}

test("defaultWorkspacePath selects workspace by role priority", () => {
  assert.equal(defaultWorkspacePath(["requester", "approver", "support"]), "/requests");
  assert.equal(defaultWorkspacePath(["approver", "support"]), "/approvals");
  assert.equal(defaultWorkspacePath(["support"]), "/support");
  assert.equal(defaultWorkspacePath([]), "/");
});

test("mergeConversationTurn deduplicates by sequence and preserves ordering and ticket link", () => {
  const cid = "11111111-1111-1111-1111-111111111111";
  const prev = {
    conversation_id: cid,
    created_at: "2026-06-01T10:00:00Z",
    ticket_id: null,
    draft_version: 1,
    phase: "collecting",
    draft: null,
    missing_fields: ["quantity"],
    messages: [
      { turn_id: "t1", sequence: 1, speaker: "requester", text: "Need headset", citations: [] },
      { turn_id: "t1", sequence: 2, speaker: "agent", text: "How many?", citations: [] },
    ],
    allowed_actions: ["text", "clarification", "cancel"],
    outcome: "clarify",
    pending_input: null,
  };
  const incoming = {
    ...prev,
    draft_version: 2,
    phase: "ready_to_submit",
    missing_fields: [],
    messages: [
      { turn_id: "t2", sequence: 4, speaker: "agent", text: "Ready to submit", citations: [] },
      { turn_id: "t2", sequence: 3, speaker: "requester", text: "One headset", citations: [] },
      { turn_id: "t1", sequence: 2, speaker: "agent", text: "How many?", citations: [] },
    ],
    allowed_actions: ["submit", "edit", "cancel"],
    outcome: "preview",
  };

  const merged = mergeConversationTurn(prev, incoming);
  assert.deepEqual(
    merged.messages.map((m) => m.sequence),
    [1, 2, 3, 4],
  );
  assert.equal(merged.draft_version, 2);
  assert.equal(merged.phase, "ready_to_submit");
});

test("api client sends same-origin credentials, CSRF token, and Idempotency-Key headers", async () => {
  const calls = [];
  const mockFetch = async (url, init) => {
    calls.push({ url, init });
    if (url === "/api/auth/logout") return jsonResponse(null, 204);
    return jsonResponse({ ok: true }, 200);
  };

  await api.login("demo.requester", "synthetic-password", mockFetch);
  assert.equal(calls[0].url, "/api/auth/login");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.headers["X-CSRF-Token"], undefined);

  await api.createConversation("csrf-123", "idem-conv-1", mockFetch);
  assert.equal(calls[1].url, "/api/conversations");
  assert.equal(calls[1].init.headers["X-CSRF-Token"], "csrf-123");
  assert.equal(calls[1].init.headers["Idempotency-Key"], "idem-conv-1");
  assert.equal(calls[1].init.body, "{}");

  await api.confirmTicket(
    {
      conversation_id: "11111111-1111-1111-1111-111111111111",
      draft_version: 2,
      confirmed: true,
      intent: "submit",
    },
    "csrf-123",
    "idem-ticket-1",
    mockFetch,
  );
  assert.equal(calls[2].url, "/api/tickets");
  assert.equal(calls[2].init.headers["X-CSRF-Token"], "csrf-123");
  assert.equal(calls[2].init.headers["Idempotency-Key"], "idem-ticket-1");
  assert.deepEqual(JSON.parse(calls[2].init.body), {
    conversation_id: "11111111-1111-1111-1111-111111111111",
    draft_version: 2,
    confirmed: true,
    intent: "submit",
  });

  await api.decideApproval(
    "22222222-2222-2222-2222-222222222222",
    { decision: "reject", revision: 1, ticket_version: 1, reason: "Out of budget" },
    "csrf-mgr",
    "idem-dec-1",
    mockFetch,
  );
  assert.equal(calls[3].url, "/api/approvals/22222222-2222-2222-2222-222222222222/decision");
  assert.equal(calls[3].init.headers["X-CSRF-Token"], "csrf-mgr");
  assert.equal(calls[3].init.headers["Idempotency-Key"], "idem-dec-1");

  await api.performSupportAction(
    "33333333-3333-3333-3333-333333333333",
    { action: "complete", revision: 1, ticket_version: 3 },
    "csrf-sup",
    "idem-sup-1",
    mockFetch,
  );
  assert.equal(calls[4].url, "/api/tickets/33333333-3333-3333-3333-333333333333/support-actions");
  assert.equal(calls[4].init.headers["X-CSRF-Token"], "csrf-sup");
  assert.equal(calls[4].init.headers["Idempotency-Key"], "idem-sup-1");

  await api.listTickets("support", mockFetch);
  assert.equal(calls[5].url, "/api/tickets?view=support");

  await api.getTicket("33333333-3333-3333-3333-333333333333", "requester", mockFetch);
  assert.equal(calls[6].url, "/api/tickets/33333333-3333-3333-3333-333333333333?view=requester");

  const logoutResult = await api.logout("csrf-123", mockFetch);
  assert.equal(logoutResult, undefined);
  assert.equal(calls[7].init.headers["X-CSRF-Token"], "csrf-123");
});

test("api client parses HTTP error statuses and Retry-After headers", async () => {
  for (const [status, detail, headers] of [
    [401, "Authentication required", {}],
    [403, "Invalid CSRF token", {}],
    [404, "Not found", {}],
    [409, "Conflicting state", {}],
    [422, "Quantity must be an integer between 1 and 5", {}],
    [429, "Too many login attempts", { "retry-after": "45" }],
    [503, "Service unavailable", {}],
  ]) {
    await assert.rejects(
      api.getMe(async () => jsonResponse({ detail }, status, headers)),
      (err) => {
        assert.ok(err instanceof ApiError);
        assert.equal(err.status, status);
        assert.equal(err.detail, detail);
        if (status === 429) {
          assert.equal(err.retryAfter, 45);
          assert.match(describeApiError(err), /45 seconds/);
        } else if (status === 422) {
          assert.equal(describeApiError(err), detail);
        } else {
          assert.ok(describeApiError(err).length > 0);
        }
        return true;
      },
    );
  }
});

test("formatting helpers render UTC timestamps, labels, and tones", () => {
  assert.equal(formatUtcTimestamp("2026-06-15T10:30:00+00:00"), "2026-06-15 10:30 UTC");
  assert.equal(formatUtcTimestamp(null), "—");
  assert.equal(formatRole("requester"), "Requester");
  assert.equal(formatRole("support"), "IT Support");
  assert.equal(formatCategory("equipment"), "Equipment request");
  assert.equal(formatCategory(null), "Not determined");
  assert.equal(formatCategory(undefined), "Not determined");
  assert.equal(formatDurationHours(1), "1 hour");
  assert.equal(formatDurationHours(24), "24 hours");
  assert.equal(formatLocalTimestamp(null), "—");
  assert.equal(
    formatLocalTimestamp("2027-01-05T02:38:00Z", { timeZone: "UTC", includeTimeZone: false }),
    "05 Jan 2027, 02:38",
  );
  assert.equal(
    formatLocalTimestamp("2027-01-05T02:38:00Z", { timeZone: "UTC" }),
    "05 Jan 2027, 02:38 UTC",
  );
  assert.equal(
    formatLocalTimestamp("2026-06-15T10:30:00Z", { timeZone: "Asia/Ho_Chi_Minh" }),
    "15 Jun 2026, 17:30 GMT+7",
  );
  assert.equal(getLocalTimeZoneLabel({ timeZone: "UTC" }), "UTC");
  assert.equal(getLocalTimeZoneLabel({ timeZone: "Asia/Ho_Chi_Minh" }), "Asia/Ho_Chi_Minh");
  assert.equal(getLocalTimeZoneLabel({ timeZone: "America/New_York" }), "America/New_York");
  assert.equal(formatTimeZoneNote({ timeZone: "UTC" }), "All times in UTC");
  assert.equal(formatTimeZoneNote({ timeZone: "Asia/Ho_Chi_Minh" }), "All times in Asia/Ho_Chi_Minh");
  assert.equal(formatTimeZoneNote({ timeZone: "America/New_York" }), "All times in America/New_York");
  // Winter (EST, UTC-5) vs Summer (EDT, UTC-4) timestamps convert accurately under one stable IANA label.
  assert.equal(
    formatLocalTimestamp("2026-01-15T15:00:00Z", {
      timeZone: "America/New_York",
      includeTimeZone: false,
    }),
    "15 Jan 2026, 10:00",
  );
  assert.equal(
    formatLocalTimestamp("2026-07-15T15:00:00Z", {
      timeZone: "America/New_York",
      includeTimeZone: false,
    }),
    "15 Jul 2026, 11:00",
  );
  assert.equal(formatPhase("collecting"), "In progress");
  assert.equal(formatPhase("ready_to_submit"), "Ready to submit");
  assert.equal(formatFieldName("quantity"), "Quantity (1–5)");
  assert.equal(formatTimelineAction("approval_requested"), "Approval requested");
  assert.equal(formatTimelineAction("started", "software"), "Investigation started");
  assert.equal(formatTimelineAction("started", "equipment"), "Fulfillment started");
  assert.equal(formatStatusTransition("Open", "Open"), null);
  assert.equal(formatStatusTransition("In progress", "In progress"), null);
  assert.equal(formatStatusTransition("Open", "In progress"), "Open → In progress");
  assert.equal(formatStatusTransition(null, "Pending approval"), "Pending approval");
  assert.equal(formatStatusTransition(null, null), null);
  assert.equal(
    formatCitationChipLabel(0, "11111111-2222-3333-4444-555555555555", {
      title: "VPN Guide",
      section: "Split-Tunnel DNS",
    }),
    "Source 1 · VPN Guide — Split-Tunnel DNS",
  );
  assert.equal(
    formatCitationChipLabel(1, "11111111-2222-3333-4444-555555555555", null),
    "Source 2 · #11111111",
  );
  assert.equal(
    formatCitationChipLabel(0, "desktop-sync-client-troubleshooting#v1", null),
    "Source 1 · Desktop Sync Client Troubleshooting (Version 1)",
  );
  assert.deepEqual(parseCitationRef("11111111-2222-3333-4444-555555555555"), {
    kind: "chunk",
    chunkId: "11111111-2222-3333-4444-555555555555",
  });
  assert.deepEqual(parseCitationRef("desktop-sync-client-troubleshooting#v1"), {
    kind: "document",
    slug: "desktop-sync-client-troubleshooting",
    version: 1,
  });
  assert.deepEqual(parseCitationRef("not a valid ref"), {
    kind: "unresolvable",
    raw: "not a valid ref",
  });
  assert.equal(
    formatUnresolvableCitationLabel("vpn-client-connection-troubleshooting#v2"),
    "Vpn Client Connection Troubleshooting (Version 2)",
  );
  assert.equal(formatDecision("pending"), "Pending");
  assert.equal(formatDecision("approved"), "Approved");
  assert.equal(formatDecision("rejected"), "Rejected");
  assert.equal(statusTone("Fulfilled"), "success");
  assert.equal(statusTone("Needs attention"), "warning");
  assert.equal(statusTone("Rejected"), "danger");
  assert.equal(priorityTone("P1"), "danger");
  assert.equal(priorityTone("P2"), "warning");
  assert.equal(priorityTone("P4"), "neutral");
});

test("isConversationStale blocks actions while loading or when conversation ID mismatches", () => {
  const convA = { conversation_id: "conv-a", draft_version: 1 };
  assert.equal(isConversationStale("conv-a", convA, false), false);
  assert.equal(isConversationStale("conv-a", convA, true), true);
  assert.equal(isConversationStale("conv-b", convA, false), true);
  assert.equal(isConversationStale("conv-a", null, false), true);
  assert.equal(isConversationStale(null, convA, false), true);
});

test("decideConversationSelection preserves pending loads, retries failed loads, and switches on change", () => {
  assert.equal(decideConversationSelection("conv-a", "conv-a", null, true), "noop");
  assert.equal(decideConversationSelection("conv-a", "conv-a", "conv-a", false), "noop");
  assert.equal(decideConversationSelection("conv-a", "conv-a", null, false), "retry");
  assert.equal(decideConversationSelection("conv-b", "conv-a", "conv-a", false), "switch");
  assert.equal(decideConversationSelection("conv-b", "conv-a", null, true), "switch");
  assert.equal(decideConversationSelection("conv-a", null, null, false), "switch");
});

test("shouldRefreshAfterTurn triggers authoritative reload on retries and version regressions", () => {
  const prev = { conversation_id: "c1", draft_version: 3 };
  assert.equal(shouldRefreshAfterTurn(prev, { conversation_id: "c1", draft_version: 4 }, false), false);
  assert.equal(shouldRefreshAfterTurn(prev, { conversation_id: "c1", draft_version: 4 }, true), true);
  assert.equal(shouldRefreshAfterTurn(prev, { conversation_id: "c1", draft_version: 2 }, false), true);
});

test("isApprovalDetail distinguishes approval projections from full ticket details", async () => {
  const approvalPayload = {
    approval_id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    ticket_id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    category: "equipment",
    decision: "pending",
  };
  const ticketPayload = {
    view: "requester",
    ticket_id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    timeline: [],
    allocated_asset_tags: [],
  };
  assert.equal(isApprovalDetail(approvalPayload), true);
  assert.equal(isApprovalDetail(ticketPayload), false);

  const urls = [];
  await api.getTicket("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", undefined, async (url) => {
    urls.push(url);
    return jsonResponse(approvalPayload, 200);
  });
  await api.getTicket("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "approval", async (url) => {
    urls.push(url);
    return jsonResponse(approvalPayload, 200);
  });
  assert.deepEqual(urls, [
    "/api/tickets/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    "/api/tickets/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb?view=approval",
  ]);
});

test("performVerifiedSignOut handles clean logout, network failure before backend, and failure after revocation", async () => {
  const activeUser = {
    user_id: "u1",
    display_name: "Demo Requester",
    roles: ["requester"],
    csrf_token: "fresh-csrf-token",
  };

  // 1. Clean 204 logout.
  const ok = await performVerifiedSignOut("csrf-1", {
    logout: async () => undefined,
    getMe: async () => activeUser,
  });
  assert.deepEqual(ok, { status: "signed_out" });

  // 2. Network failure BEFORE logout reaches backend: getMe still returns 200 active user.
  const beforeBackend = await performVerifiedSignOut("csrf-1", {
    logout: async () => {
      throw new ApiError(503, "Network failed");
    },
    getMe: async () => activeUser,
  });
  assert.equal(beforeBackend.status, "uncertain");
  assert.deepEqual(beforeBackend.refreshedUser, activeUser);
  assert.match(beforeBackend.error, /still active/i);

  // 3. Network failure AFTER logout reached backend: getMe confirms 401 revoked.
  const afterRevocation = await performVerifiedSignOut("csrf-1", {
    logout: async () => {
      throw new ApiError(503, "Connection reset after commit");
    },
    getMe: async () => {
      throw new ApiError(401, "Authentication required");
    },
  });
  assert.deepEqual(afterRevocation, { status: "signed_out" });

  // 4. Both logout and getMe fail while offline: stays uncertain without claiming signed out.
  const offline = await performVerifiedSignOut("csrf-1", {
    logout: async () => {
      throw new ApiError(503, "Offline");
    },
    getMe: async () => {
      throw new ApiError(503, "Offline");
    },
  });
  assert.equal(offline.status, "uncertain");
  assert.equal(offline.refreshedUser, null);
  assert.match(offline.error, /Unable to confirm sign-out/i);
});

test("api client supports T14–T16 KB citation lookup, ticket revision, and support notes", async () => {
  const calls = [];
  const mockFetch = async (url, init) => {
    calls.push({ url, init });
    return jsonResponse({ ok: true }, 200);
  };

  await api.getKnowledgeChunk("44444444-4444-4444-4444-444444444444", mockFetch);
  assert.equal(calls[0].url, "/api/kb/chunks/44444444-4444-4444-4444-444444444444");
  assert.equal(calls[0].init.method, "GET");

  await api.resolveCitation("desktop-sync-client-troubleshooting#v1", mockFetch);
  assert.equal(calls[1].url, "/api/kb/documents/desktop-sync-client-troubleshooting/versions/1");
  assert.equal(calls[1].init.method, "GET");

  await api.resolveCitation("44444444-4444-4444-4444-444444444444", mockFetch);
  assert.equal(calls[2].url, "/api/kb/chunks/44444444-4444-4444-4444-444444444444");

  const callsBeforeBad = calls.length;
  await assert.rejects(api.resolveCitation("invalid/slug#v0", mockFetch), (err) => {
    assert.ok(err instanceof ApiError);
    assert.equal(err.status, 404);
    return true;
  });
  assert.equal(calls.length, callsBeforeBad, "Unresolvable citation must never send an HTTP request");

  await api.reviseTicket(
    "55555555-5555-5555-5555-555555555555",
    { revision: 1, ticket_version: 2, level: "edit", justification: "Need edit access for Q3" },
    "csrf-req",
    "idem-rev-1",
    mockFetch,
  );
  assert.equal(calls[3].url, "/api/tickets/55555555-5555-5555-5555-555555555555");
  assert.equal(calls[3].init.method, "PATCH");
  assert.equal(calls[3].init.headers["X-CSRF-Token"], "csrf-req");
  assert.equal(calls[3].init.headers["Idempotency-Key"], "idem-rev-1");
  assert.deepEqual(JSON.parse(calls[3].init.body), {
    revision: 1,
    ticket_version: 2,
    level: "edit",
    justification: "Need edit access for Q3",
  });

  await api.performSupportAction(
    "66666666-6666-6666-6666-666666666666",
    { action: "resolve", revision: 1, ticket_version: 3, note: "Cleared corrupted token cache" },
    "csrf-sup",
    "idem-res-1",
    mockFetch,
  );
  assert.equal(calls[4].url, "/api/tickets/66666666-6666-6666-6666-666666666666/support-actions");
  assert.deepEqual(JSON.parse(calls[4].init.body), {
    action: "resolve",
    revision: 1,
    ticket_version: 3,
    note: "Cleared corrupted token cache",
  });
});

test("formatAccessLevel, priority labels, SLA constants, terminal status, and ticket actions", () => {
  assert.equal(formatAccessLevel("read_only"), "Read-only");
  assert.equal(formatAccessLevel("edit"), "Edit");
  assert.equal(formatAccessLevel(null), "—");
  assert.equal(formatPriority("P1"), "P1 · Critical");
  assert.equal(formatPriority("P2"), "P2 · High");
  assert.equal(formatPriority("P3"), "P3 · Medium");
  assert.equal(formatPriority("P4"), "P4 · Low");
  assert.match(formatPriorityDescription("P1"), /Organization-wide/i);
  assert.match(formatPriorityDescription("P2"), /Team work blocked/i);
  assert.match(formatPriorityDescription("P4"), /Routine/i);
  assert.equal(SLA_SECTION_LABEL, "Service targets (SLA)");
  assert.equal(FIRST_RESPONSE_LABEL, "First response due");
  assert.equal(FINAL_DISPOSITION_LABEL, "Final disposition due");
  assert.match(FIRST_RESPONSE_HELP, /initial/i);
  assert.match(FINAL_DISPOSITION_HELP, /final ticket outcome/i);
  assert.equal(isTerminalTicketStatus("Fulfilled"), true);
  assert.equal(isTerminalTicketStatus("Resolved"), true);
  assert.equal(isTerminalTicketStatus("Rejected"), true);
  assert.equal(isTerminalTicketStatus("Failed"), true);
  assert.equal(isTerminalTicketStatus("In progress"), false);
  assert.equal(isTerminalTicketStatus("Pending approval"), false);
  assert.equal(formatTicketAction("start", "software"), "Start investigation");
  assert.equal(formatTicketAction("start", "equipment"), "Start fulfillment");
  assert.equal(formatTicketAction("complete", "equipment"), "Allocate and fulfill");
  assert.equal(formatTicketAction("record_work"), "Add work note");
  assert.equal(formatTicketAction("resolve"), "Mark resolved");
  assert.equal(formatTicketAction("revise"), "Revise request");
  assert.equal(formatTicketAction("reconcile"), "Verify fulfillment state");
  assert.equal(formatTicketAction("retry"), "Retry fulfillment");
  assert.equal(formatTicketAction("close_failed"), "Close as failed");
});

test("deriveConversationTitle builds readable titles from existing draft or message data", () => {
  const cid = "11111111-2222-3333-4444-555555555555";
  assert.equal(
    deriveConversationTitle({
      conversation_id: cid,
      draft: { category: "equipment", item: "headset", quantity: 2 },
      messages: [],
    }),
    "2 × headset",
  );
  assert.equal(
    deriveConversationTitle({
      conversation_id: cid,
      draft: { category: "access", application_name: "Analytics Portal", level: "read_only" },
      messages: [],
    }),
    "Analytics Portal (Read-only)",
  );
  assert.equal(
    deriveConversationTitle({
      conversation_id: cid,
      draft: { category: "software", product: "Desktop Sync Client", symptoms: "SYNC-4018" },
      messages: [],
    }),
    "Desktop Sync Client — SYNC-4018",
  );
  assert.equal(
    deriveConversationTitle({
      conversation_id: cid,
      draft: null,
      messages: [{ speaker: "requester", text: "Need help with VPN disconnect on macOS" }],
    }),
    "Need help with VPN disconnect on macOS",
  );
  assert.equal(
    deriveConversationTitle({
      conversation_id: cid,
      draft: null,
      messages: [],
    }),
    "Conversation #11111111",
  );
});
