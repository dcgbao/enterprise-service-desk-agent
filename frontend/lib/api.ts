import type {
  ApprovalDecisionRequest,
  ApprovalDecisionResponse,
  ApprovalDetail,
  ConfirmTicketRequest,
  ConfirmTicketResponse,
  ConversationInfo,
  ConversationView,
  CurrentUser,
  DisplayMessage,
  KnowledgePassage,
  ReviseTicketRequest,
  RevisionResponse,
  Role,
  SupportActionRequest,
  SupportActionResponse,
  TicketDetail,
  TicketSummary,
  TicketViewScope,
  TurnRequest,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly retryAfter: number | null;

  constructor(status: number, detail: string, retryAfter: number | null = null) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.retryAfter = retryAfter;
  }
}

export function generateIdempotencyKey(): string {
  return crypto.randomUUID();
}

export function defaultWorkspacePath(roles: readonly Role[]): string {
  if (roles.includes("requester")) return "/requests";
  if (roles.includes("approver")) return "/approvals";
  if (roles.includes("support")) return "/support";
  return "/";
}

export function isApprovalDetail(
  payload: TicketDetail | ApprovalDetail,
): payload is ApprovalDetail {
  return "approval_id" in payload && typeof payload.approval_id === "string";
}

export function isConversationStale(
  selectedId: string | null,
  displayed: ConversationView | null,
  loadingDetail: boolean,
): boolean {
  return loadingDetail || !selectedId || !displayed || displayed.conversation_id !== selectedId;
}

export type ConversationSelectionAction = "noop" | "retry" | "switch";

export function decideConversationSelection(
  targetId: string,
  selectedId: string | null,
  loadedId: string | null,
  loadingDetail: boolean,
): ConversationSelectionAction {
  if (targetId === selectedId) {
    if (loadingDetail || loadedId === targetId) {
      return "noop";
    }
    return "retry";
  }
  return "switch";
}

export function shouldRefreshAfterTurn(
  previous: ConversationView | null,
  incoming: ConversationView,
  wasRetry: boolean,
): boolean {
  if (wasRetry) return true;
  if (
    previous &&
    previous.conversation_id === incoming.conversation_id &&
    incoming.draft_version < previous.draft_version
  ) {
    return true;
  }
  return false;
}

export function mergeConversationTurn(
  previous: ConversationView | null,
  incoming: ConversationView,
): ConversationView {
  const bySequence = new Map<number, DisplayMessage>();
  if (previous && previous.conversation_id === incoming.conversation_id) {
    for (const message of previous.messages) {
      bySequence.set(message.sequence, message);
    }
  }
  for (const message of incoming.messages) {
    bySequence.set(message.sequence, message);
  }
  const merged = Array.from(bySequence.values()).sort((a, b) => a.sequence - b.sequence);
  return {
    ...incoming,
    ticket_id: incoming.ticket_id ?? previous?.ticket_id ?? null,
    messages: merged,
  };
}

export type SignOutOutcome =
  | { status: "signed_out" }
  | { status: "uncertain"; error: string; refreshedUser: CurrentUser | null };

export interface SignOutDeps {
  logout: (csrfToken: string) => Promise<void>;
  getMe: () => Promise<CurrentUser>;
}

/**
 * Confirm server-side revocation before reporting a signed-out state.
 *
 * If POST /api/auth/logout fails (network drop, 503, etc.), probes GET /api/auth/me:
 * - 401 confirms the backend already revoked the session.
 * - 200 proves the session is still active and returns fresh identity/CSRF for retry.
 * - Another error leaves logout status uncertain so private UI stays hidden with retry.
 */
export async function performVerifiedSignOut(
  csrfToken: string | null | undefined,
  deps: SignOutDeps,
): Promise<SignOutOutcome> {
  if (!csrfToken) {
    try {
      const current = await deps.getMe();
      return performVerifiedSignOut(current.csrf_token, deps);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        return { status: "signed_out" };
      }
      return {
        status: "uncertain",
        error: "Unable to confirm sign-out. Retry to revoke your session.",
        refreshedUser: null,
      };
    }
  }

  try {
    await deps.logout(csrfToken);
    return { status: "signed_out" };
  } catch (logoutError) {
    if (logoutError instanceof ApiError && logoutError.status === 401) {
      return { status: "signed_out" };
    }

    try {
      const stillActive = await deps.getMe();
      return {
        status: "uncertain",
        error: "Sign-out did not complete; your session is still active. Retry sign-out.",
        refreshedUser: stillActive,
      };
    } catch (probeError) {
      if (probeError instanceof ApiError && probeError.status === 401) {
        return { status: "signed_out" };
      }
      return {
        status: "uncertain",
        error: `Unable to confirm sign-out. ${describeApiError(logoutError, "Retry to revoke your session.")}`,
        refreshedUser: null,
      };
    }
  }
}

export function describeApiError(error: unknown, fallback = "Unable to complete the request."): string {
  if (error instanceof ApiError) {
    switch (error.status) {
      case 401:
        return "Your session has expired. Sign in again to continue.";
      case 403:
        return "The request was rejected by origin or session security checks. Reload and try again.";
      case 404:
        return "This record is unavailable or you are not authorized to access it.";
      case 409:
        return "This record changed before your action completed. The latest state has been loaded.";
      case 422:
        return error.detail || "Check the submitted details and try again.";
      case 429:
        return error.retryAfter
          ? `Rate limit or capacity reached. Retry after ${error.retryAfter} seconds.`
          : "Service capacity reached. Please retry shortly.";
      case 503:
        return "The service is temporarily unavailable. Retry shortly.";
      default:
        return error.detail || fallback;
    }
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
}

interface RequestOptions {
  method?: "GET" | "POST" | "PATCH";
  body?: unknown;
  csrfToken?: string | null;
  idempotencyKey?: string;
  fetchImpl?: typeof fetch;
}

async function requestJson<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && options.csrfToken) {
    headers["X-CSRF-Token"] = options.csrfToken;
  }
  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }

  const doFetch = options.fetchImpl ?? fetch;
  let response: Response;
  try {
    response = await doFetch(path, {
      method,
      credentials: "same-origin",
      cache: "no-store",
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    });
  } catch {
    throw new ApiError(503, "Unable to reach the service. Check your connection and retry.");
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const retryHeader = response.headers.get("retry-after");
  const retryAfter = retryHeader && /^\d+$/.test(retryHeader) ? Number.parseInt(retryHeader, 10) : null;

  let payload: unknown = null;
  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    const detail =
      payload && typeof payload === "object" && "detail" in payload && typeof payload.detail === "string"
        ? payload.detail
        : `Request failed (${response.status})`;
    throw new ApiError(response.status, detail, retryAfter);
  }

  return payload as T;
}

export const api = {
  getMe(fetchImpl?: typeof fetch): Promise<CurrentUser> {
    return requestJson<CurrentUser>("/api/auth/me", { fetchImpl });
  },

  login(login: string, password: string, fetchImpl?: typeof fetch): Promise<CurrentUser> {
    return requestJson<CurrentUser>("/api/auth/login", {
      method: "POST",
      body: { login, password },
      fetchImpl,
    });
  },

  logout(csrfToken: string, fetchImpl?: typeof fetch): Promise<void> {
    return requestJson<void>("/api/auth/logout", {
      method: "POST",
      csrfToken,
      fetchImpl,
    });
  },

  listConversations(fetchImpl?: typeof fetch): Promise<ConversationInfo[]> {
    return requestJson<ConversationInfo[]>("/api/conversations", { fetchImpl });
  },

  createConversation(
    csrfToken: string,
    idempotencyKey: string,
    fetchImpl?: typeof fetch,
  ): Promise<ConversationInfo> {
    return requestJson<ConversationInfo>("/api/conversations", {
      method: "POST",
      body: {},
      csrfToken,
      idempotencyKey,
      fetchImpl,
    });
  },

  getConversation(conversationId: string, fetchImpl?: typeof fetch): Promise<ConversationView> {
    return requestJson<ConversationView>(`/api/conversations/${encodeURIComponent(conversationId)}`, {
      fetchImpl,
    });
  },

  postTurn(
    conversationId: string,
    turn: TurnRequest,
    csrfToken: string,
    fetchImpl?: typeof fetch,
  ): Promise<ConversationView> {
    return requestJson<ConversationView>(
      `/api/conversations/${encodeURIComponent(conversationId)}/turns`,
      {
        method: "POST",
        body: turn,
        csrfToken,
        fetchImpl,
      },
    );
  },

  confirmTicket(
    payload: ConfirmTicketRequest,
    csrfToken: string,
    idempotencyKey: string,
    fetchImpl?: typeof fetch,
  ): Promise<ConfirmTicketResponse> {
    return requestJson<ConfirmTicketResponse>("/api/tickets", {
      method: "POST",
      body: payload,
      csrfToken,
      idempotencyKey,
      fetchImpl,
    });
  },

  listTickets(view: TicketViewScope, fetchImpl?: typeof fetch): Promise<TicketSummary[]> {
    return requestJson<TicketSummary[]>(`/api/tickets?view=${encodeURIComponent(view)}`, {
      fetchImpl,
    });
  },

  getTicket(
    ticketId: string,
    view?: TicketViewScope | "approval",
    fetchImpl?: typeof fetch,
  ): Promise<TicketDetail | ApprovalDetail> {
    const query = view ? `?view=${encodeURIComponent(view)}` : "";
    return requestJson<TicketDetail | ApprovalDetail>(
      `/api/tickets/${encodeURIComponent(ticketId)}${query}`,
      {
        fetchImpl,
      },
    );
  },

  listApprovals(fetchImpl?: typeof fetch): Promise<ApprovalDetail[]> {
    return requestJson<ApprovalDetail[]>("/api/approvals", { fetchImpl });
  },

  getApproval(approvalId: string, fetchImpl?: typeof fetch): Promise<ApprovalDetail> {
    return requestJson<ApprovalDetail>(`/api/approvals/${encodeURIComponent(approvalId)}`, {
      fetchImpl,
    });
  },

  decideApproval(
    approvalId: string,
    payload: ApprovalDecisionRequest,
    csrfToken: string,
    idempotencyKey: string,
    fetchImpl?: typeof fetch,
  ): Promise<ApprovalDecisionResponse> {
    return requestJson<ApprovalDecisionResponse>(
      `/api/approvals/${encodeURIComponent(approvalId)}/decision`,
      {
        method: "POST",
        body: payload,
        csrfToken,
        idempotencyKey,
        fetchImpl,
      },
    );
  },

  performSupportAction(
    ticketId: string,
    payload: SupportActionRequest,
    csrfToken: string,
    idempotencyKey: string,
    fetchImpl?: typeof fetch,
  ): Promise<SupportActionResponse> {
    return requestJson<SupportActionResponse>(
      `/api/tickets/${encodeURIComponent(ticketId)}/support-actions`,
      {
        method: "POST",
        body: payload,
        csrfToken,
        idempotencyKey,
        fetchImpl,
      },
    );
  },

  reviseTicket(
    ticketId: string,
    payload: ReviseTicketRequest,
    csrfToken: string,
    idempotencyKey: string,
    fetchImpl?: typeof fetch,
  ): Promise<RevisionResponse> {
    return requestJson<RevisionResponse>(`/api/tickets/${encodeURIComponent(ticketId)}`, {
      method: "PATCH",
      body: payload,
      csrfToken,
      idempotencyKey,
      fetchImpl,
    });
  },

  getKnowledgeChunk(chunkId: string, fetchImpl?: typeof fetch): Promise<KnowledgePassage> {
    return requestJson<KnowledgePassage>(`/api/kb/chunks/${encodeURIComponent(chunkId)}`, {
      fetchImpl,
    });
  },

  getKnowledgeDocument(
    slug: string,
    version: number,
    fetchImpl?: typeof fetch,
  ): Promise<KnowledgePassage> {
    return requestJson<KnowledgePassage>(
      `/api/kb/documents/${encodeURIComponent(slug)}/versions/${encodeURIComponent(String(version))}`,
      { fetchImpl },
    );
  },

  resolveCitation(ref: string, fetchImpl?: typeof fetch): Promise<KnowledgePassage> {
    const trimmed = ref.trim();
    if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(trimmed)) {
      return api.getKnowledgeChunk(trimmed, fetchImpl);
    }
    const docMatch = /^([a-z0-9][a-z0-9-]{0,127})#v([1-9]\d*)$/.exec(trimmed);
    if (docMatch) {
      return api.getKnowledgeDocument(docMatch[1], Number.parseInt(docMatch[2], 10), fetchImpl);
    }
    return Promise.reject(new ApiError(404, "Citation reference cannot be resolved."));
  },
};
