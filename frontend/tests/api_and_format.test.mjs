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
  formatCategory,
  formatFieldName,
  formatPhase,
  formatRole,
  formatTimelineAction,
  formatUtcTimestamp,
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
  assert.equal(formatCategory("equipment"), "Equipment request");
  assert.equal(formatPhase("ready_to_submit"), "Ready to confirm");
  assert.equal(formatFieldName("quantity"), "Quantity (1–5)");
  assert.equal(formatTimelineAction("approval_requested"), "Approval requested");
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
