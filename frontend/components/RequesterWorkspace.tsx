"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import {
  ApiError,
  api,
  decideConversationSelection,
  describeApiError,
  generateIdempotencyKey,
  isConversationStale,
  mergeConversationTurn,
  shouldRefreshAfterTurn,
} from "../lib/api";
import {
  FINAL_DISPOSITION_HELP,
  FINAL_DISPOSITION_LABEL,
  FIRST_RESPONSE_HELP,
  SLA_SECTION_LABEL,
  deriveConversationTitle,
  formatAccessLevel,
  formatCategory,
  formatCitationChipLabel,
  formatDurationHours,
  formatFieldName,
  formatLocalTimestamp,
  formatPhase,
  formatPriority,
  formatPriorityDescription,
  formatTimeZoneNote,
  getLocalTimeZoneLabel,
  isTerminalTicketStatus,
  parseCitationRef,
  priorityTone,
  shortId,
  statusTone,
} from "../lib/format";
import type {
  Category,
  ConfirmTicketResponse,
  ConversationInfo,
  ConversationView,
  DraftPhase,
  KnowledgePassage,
  TicketSummary,
  TurnRequest,
} from "../lib/types";
import { useAuth } from "./AuthProvider";
import { CitationInspector } from "./CitationInspector";
import { StatusBadge } from "./StatusBadge";

type RequesterSection = "intake" | "tickets";
type CategoryFilter = "all" | Category;

const NORMAL_OUTCOMES = new Set([
  "preview",
  "clarify",
  "guidance",
  "escalation_offer",
  "resolved",
  "cancelled",
  "out_of_scope",
  "closed",
]);

const REQUEST_SUGGESTIONS: readonly {
  category: Category;
  kicker: string;
  title: string;
  prompt: string;
}[] = [
  {
    category: "software",
    kicker: "Software",
    title: "Troubleshoot an app error",
    prompt: "Desktop Sync Client shows error SYNC-4018 on macOS 15.",
  },
  {
    category: "equipment",
    kicker: "Equipment",
    title: "Request hardware (1–5 units)",
    prompt: "I need 1 headset for daily customer calls.",
  },
  {
    category: "access",
    kicker: "Access",
    title: "Request application access",
    prompt: "I need read-only access to Analytics Portal for quarterly reporting.",
  },
];

export function RequesterWorkspace() {
  const { user, handleUnauthorized } = useAuth();
  const searchParams = useSearchParams();
  const queryConvId = searchParams.get("conversation");
  const activeSection: RequesterSection =
    searchParams.get("tab") === "tickets" ? "tickets" : "intake";

  const [conversations, setConversations] = useState<ConversationInfo[]>([]);
  const [conversationMeta, setConversationMeta] = useState<
    Record<string, { title: string; phase: DraftPhase; category: Category | null }>
  >({});
  const [selectedId, setSelectedId] = useState<string | null>(queryConvId);
  const [conversation, setConversation] = useState<ConversationView | null>(null);
  const [tickets, setTickets] = useState<TicketSummary[]>([]);
  const [categoryFilter, setCategoryFilter] = useState<CategoryFilter>("all");
  const [selectedCitationId, setSelectedCitationId] = useState<string | null>(null);
  const [citationMeta, setCitationMeta] = useState<Record<string, KnowledgePassage>>({});
  const [unresolvedCitations, setUnresolvedCitations] = useState<Record<string, true>>({});
  const fetchedCitationsRef = useRef<Set<string>>(new Set());

  const [loadingList, setLoadingList] = useState(true);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [loadingTickets, setLoadingTickets] = useState(true);
  const [creatingConv, setCreatingConv] = useState(false);
  const [sendingTurn, setSendingTurn] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const [messageText, setMessageText] = useState("");
  const [editMode, setEditMode] = useState(false);
  const [editText, setEditText] = useState("");
  const [banner, setBanner] = useState<{
    tone: "info" | "success" | "warning" | "danger";
    text: string;
  } | null>(null);
  const [submittedResult, setSubmittedResult] = useState<ConfirmTicketResponse | null>(null);

  // Track active selection and request sequence to discard delayed or out-of-order responses.
  const selectedIdRef = useRef<string | null>(selectedId);
  const detailRequestIdRef = useRef(0);
  const loadingDetailRef = useRef(false);

  // Preserve idempotency keys and pending turn payloads across legitimate retries.
  const createKeyRef = useRef<string | null>(null);
  const confirmKeysRef = useRef<Map<string, string>>(new Map());
  const pendingTurnRef = useRef<{ conversationId: string; request: TurnRequest } | null>(null);
  const messageInputRef = useRef<HTMLTextAreaElement | null>(null);

  const rememberConversationMeta = useCallback((view: ConversationView) => {
    setConversationMeta((prev) => ({
      ...prev,
      [view.conversation_id]: {
        title: deriveConversationTitle(view),
        phase: view.phase,
        category: view.draft?.category ?? null,
      },
    }));
  }, []);

  useEffect(() => {
    selectedIdRef.current = selectedId;
  }, [selectedId]);

  const handleApiFailure = useCallback(
    (error: unknown, fallback: string) => {
      if (error instanceof ApiError && error.status === 401) {
        handleUnauthorized();
        return;
      }
      setBanner({
        tone: error instanceof ApiError && error.status === 409 ? "warning" : "danger",
        text: describeApiError(error, fallback),
      });
    },
    [handleUnauthorized],
  );

  const loadTickets = useCallback(async () => {
    setLoadingTickets(true);
    try {
      const data = await api.listTickets("requester");
      setTickets(data);
    } catch (error) {
      handleApiFailure(error, "Unable to load your tickets.");
    } finally {
      setLoadingTickets(false);
    }
  }, [handleApiFailure]);

  const loadConversationDetail = useCallback(
    async (conversationId: string): Promise<boolean> => {
      const requestId = ++detailRequestIdRef.current;
      loadingDetailRef.current = true;
      setLoadingDetail(true);
      try {
        const view = await api.getConversation(conversationId);
        if (detailRequestIdRef.current !== requestId || selectedIdRef.current !== conversationId) {
          return false;
        }
        setConversation(view);
        rememberConversationMeta(view);
        setEditMode(false);
        setEditText("");
        if (!view.allowed_actions.includes("retry")) {
          if (pendingTurnRef.current?.conversationId === conversationId) {
            pendingTurnRef.current = null;
          }
        }
        return true;
      } catch (error) {
        if (detailRequestIdRef.current !== requestId || selectedIdRef.current !== conversationId) {
          return false;
        }
        setConversation(null);
        handleApiFailure(error, "Unable to load conversation details.");
        return false;
      } finally {
        if (detailRequestIdRef.current === requestId) {
          loadingDetailRef.current = false;
          setLoadingDetail(false);
        }
      }
    },
    [handleApiFailure],
  );

  const loadConversations = useCallback(async () => {
    setLoadingList(true);
    try {
      const list = await api.listConversations();
      setConversations(list);
      setSelectedId((prev) => {
        const preferred = selectedIdRef.current ?? prev;
        if (preferred && list.some((c) => c.conversation_id === preferred)) {
          return preferred;
        }
        const nextId = list[0]?.conversation_id ?? null;
        selectedIdRef.current = nextId;
        return nextId;
      });
    } catch (error) {
      handleApiFailure(error, "Unable to load conversations.");
    } finally {
      setLoadingList(false);
    }
  }, [handleApiFailure]);

  useEffect(() => {
    if (queryConvId && queryConvId !== selectedIdRef.current) {
      detailRequestIdRef.current += 1;
      selectedIdRef.current = queryConvId;
      loadingDetailRef.current = true;
      setSelectedId(queryConvId);
      setConversation(null);
      setLoadingDetail(true);
      setSubmittedResult(null);
      setSelectedCitationId(null);
      setEditMode(false);
    }
  }, [queryConvId]);

  useEffect(() => {
    if (!user) return;
    void loadConversations();
    void loadTickets();
  }, [user, loadConversations, loadTickets]);

  useEffect(() => {
    if (!user || !selectedId) {
      detailRequestIdRef.current += 1;
      loadingDetailRef.current = false;
      setConversation(null);
      setLoadingDetail(false);
      return;
    }
    void loadConversationDetail(selectedId);
  }, [user, selectedId, loadConversationDetail]);

  useEffect(() => {
    if (!user || !conversation) return;
    const allIds = Array.from(
      new Set(conversation.messages.flatMap((msg) => msg.citations)),
    ).filter((id) => !fetchedCitationsRef.current.has(id));
    if (allIds.length === 0) return;
    const resolvable: string[] = [];
    const immediatelyUnresolved: Record<string, true> = {};
    for (const id of allIds) {
      fetchedCitationsRef.current.add(id);
      if (parseCitationRef(id).kind === "unresolvable") {
        immediatelyUnresolved[id] = true;
      } else {
        resolvable.push(id);
      }
    }
    if (Object.keys(immediatelyUnresolved).length > 0) {
      setUnresolvedCitations((prev) => ({ ...prev, ...immediatelyUnresolved }));
    }
    if (resolvable.length === 0) return;
    let active = true;
    void Promise.allSettled(
      resolvable.map(async (ref) => ({ ref, passage: await api.resolveCitation(ref) })),
    ).then((results) => {
      if (!active) return;
      const updates: Record<string, KnowledgePassage> = {};
      const failed: Record<string, true> = {};
      results.forEach((res, idx) => {
        if (res.status === "fulfilled") {
          updates[res.value.ref] = res.value.passage;
        } else {
          failed[resolvable[idx]] = true;
        }
      });
      if (Object.keys(updates).length > 0) {
        setCitationMeta((prev) => ({ ...prev, ...updates }));
      }
      if (Object.keys(failed).length > 0) {
        setUnresolvedCitations((prev) => ({ ...prev, ...failed }));
      }
    });
    return () => {
      active = false;
    };
  }, [user, conversation]);

  function selectConversation(id: string) {
    const action = decideConversationSelection(
      id,
      selectedIdRef.current,
      conversation?.conversation_id ?? null,
      loadingDetail || loadingDetailRef.current,
    );
    if (action === "noop") {
      return;
    }
    if (action === "retry") {
      setBanner(null);
      void loadConversationDetail(id);
      return;
    }
    // Invalidate prior loads and clear stale conversation data immediately on switch.
    detailRequestIdRef.current += 1;
    selectedIdRef.current = id;
    loadingDetailRef.current = true;
    setSelectedId(id);
    setConversation(null);
    setLoadingDetail(true);
    setSubmittedResult(null);
    setSelectedCitationId(null);
    setBanner(null);
    setEditMode(false);
    setEditText("");
    pendingTurnRef.current = null;
    if (typeof window !== "undefined") {
      window.history.replaceState(null, "", `/requests?conversation=${encodeURIComponent(id)}`);
    }
  }

  async function handleNewConversation() {
    if (!user || creatingConv) return;
    setCreatingConv(true);
    setBanner(null);
    setSubmittedResult(null);
    const key = createKeyRef.current ?? generateIdempotencyKey();
    createKeyRef.current = key;
    try {
      const created = await api.createConversation(user.csrf_token, key);
      createKeyRef.current = null;
      setConversations((prev) => [
        created,
        ...prev.filter((item) => item.conversation_id !== created.conversation_id),
      ]);
      selectConversation(created.conversation_id);
    } catch (error) {
      handleApiFailure(error, "Unable to start a new conversation.");
    } finally {
      setCreatingConv(false);
    }
  }

  const staleDisplay = isConversationStale(selectedId, conversation, loadingDetail);
  const activeConversation = staleDisplay ? null : conversation;

  async function dispatchTurn(
    turnRequest: TurnRequest,
    wasRetry: boolean,
    clearInputs: () => void,
  ) {
    if (!user || !activeConversation || sendingTurn || confirming) return;
    const targetId = activeConversation.conversation_id;
    const snapshotBefore = activeConversation;
    setSendingTurn(true);
    setBanner(null);
    pendingTurnRef.current = { conversationId: targetId, request: turnRequest };
    try {
      const response = await api.postTurn(targetId, turnRequest, user.csrf_token);
      if (selectedIdRef.current !== targetId) {
        return;
      }
      clearInputs();

      // Replays return a historical turn snapshot. Fetch authoritative state before enabling actions.
      if (shouldRefreshAfterTurn(snapshotBefore, response, wasRetry)) {
        const refreshed = await loadConversationDetail(targetId);
        if (refreshed && selectedIdRef.current === targetId) {
          pendingTurnRef.current = null;
        }
        return;
      }

      setConversation((prev) => {
        if (selectedIdRef.current !== targetId) return prev;
        const merged = mergeConversationTurn(prev, response);
        rememberConversationMeta(merged);
        return merged;
      });
      if (!response.pending_input && !response.allowed_actions.includes("retry")) {
        pendingTurnRef.current = null;
      }
      if (response.outcome === "resolved") {
        setBanner({
          tone: "success",
          text: "Issue marked resolved. This conversation is closed and no ticket was created.",
        });
      } else if (response.outcome && !NORMAL_OUTCOMES.has(response.outcome)) {
        setBanner({
          tone: "warning",
          text: response.allowed_actions.includes("retry")
            ? "Your message did not finish processing. Retry to continue."
            : "Your message could not be processed automatically. Review the reply and try again.",
        });
      }
    } catch (error) {
      if (selectedIdRef.current !== targetId) {
        return;
      }
      if (error instanceof ApiError && error.status === 409) {
        pendingTurnRef.current = null;
        const refreshed = await loadConversationDetail(targetId);
        if (refreshed) {
          setBanner({
            tone: "warning",
            text: "This conversation changed before your message was accepted. The latest state has been loaded.",
          });
        }
      } else {
        handleApiFailure(error, "Unable to send your message.");
      }
    } finally {
      setSendingTurn(false);
    }
  }

  async function handleSendMessage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!activeConversation || sendingTurn || confirming) return;
    const trimmed = messageText.trim();
    if (!trimmed) return;

    const action =
      activeConversation.draft !== null &&
      activeConversation.allowed_actions.includes("clarification")
        ? "clarification"
        : "text";

    const existing = pendingTurnRef.current;
    const isSamePending = Boolean(
      existing &&
        existing.conversationId === activeConversation.conversation_id &&
        existing.request.action === action &&
        existing.request.text === trimmed &&
        existing.request.draft_version === activeConversation.draft_version &&
        existing.request.phase === activeConversation.phase,
    );
    const turnRequest: TurnRequest = isSamePending
      ? existing!.request
      : {
          turn_id: generateIdempotencyKey(),
          draft_version: activeConversation.draft_version,
          phase: activeConversation.phase,
          action,
          text: trimmed,
        };

    await dispatchTurn(turnRequest, isSamePending, () => setMessageText(""));
  }

  async function handleResolutionFeedback(resolved: boolean) {
    if (!activeConversation || sendingTurn || confirming) return;
    const existing = pendingTurnRef.current;
    const isSamePending = Boolean(
      existing &&
        existing.conversationId === activeConversation.conversation_id &&
        existing.request.action === "resolution_feedback" &&
        existing.request.resolved === resolved &&
        existing.request.draft_version === activeConversation.draft_version &&
        existing.request.phase === activeConversation.phase,
    );
    const turnRequest: TurnRequest = isSamePending
      ? existing!.request
      : {
          turn_id: generateIdempotencyKey(),
          draft_version: activeConversation.draft_version,
          phase: activeConversation.phase,
          action: "resolution_feedback",
          text: null,
          resolved,
        };

    await dispatchTurn(turnRequest, isSamePending, () => {});
  }

  async function handleSubmitEdit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!activeConversation || sendingTurn || confirming) return;
    const trimmed = editText.trim();
    if (!trimmed) return;

    const existing = pendingTurnRef.current;
    const isSamePending = Boolean(
      existing &&
        existing.conversationId === activeConversation.conversation_id &&
        existing.request.action === "edit" &&
        existing.request.text === trimmed &&
        existing.request.draft_version === activeConversation.draft_version &&
        existing.request.phase === activeConversation.phase,
    );
    const turnRequest: TurnRequest = isSamePending
      ? existing!.request
      : {
          turn_id: generateIdempotencyKey(),
          draft_version: activeConversation.draft_version,
          phase: activeConversation.phase,
          action: "edit",
          text: trimmed,
        };

    await dispatchTurn(turnRequest, isSamePending, () => {
      setEditText("");
      setEditMode(false);
    });
  }

  async function handleCancelDraft() {
    if (!activeConversation || sendingTurn || confirming) return;
    const existing = pendingTurnRef.current;
    const isSamePending = Boolean(
      existing &&
        existing.conversationId === activeConversation.conversation_id &&
        existing.request.action === "cancel" &&
        existing.request.draft_version === activeConversation.draft_version &&
        existing.request.phase === activeConversation.phase,
    );
    const turnRequest: TurnRequest = isSamePending
      ? existing!.request
      : {
          turn_id: generateIdempotencyKey(),
          draft_version: activeConversation.draft_version,
          phase: activeConversation.phase,
          action: "cancel",
          text: null,
        };

    await dispatchTurn(turnRequest, isSamePending, () => {
      setMessageText("");
      setEditMode(false);
      setEditText("");
    });
  }

  async function handleRetryPending() {
    if (!activeConversation || !activeConversation.pending_input || sendingTurn || confirming)
      return;
    await dispatchTurn(activeConversation.pending_input, true, () => {});
  }

  async function handleConfirm(intent: "submit" | "escalate") {
    if (!user || !activeConversation || confirming || sendingTurn) return;
    const targetId = activeConversation.conversation_id;
    const targetVersion = activeConversation.draft_version;
    const category = activeConversation.draft?.category ?? null;
    if (selectedIdRef.current !== targetId) return;

    setConfirming(true);
    setBanner(null);

    const keyScope = `${targetId}:${targetVersion}:${intent}`;
    let idempotencyKey = confirmKeysRef.current.get(keyScope);
    if (!idempotencyKey) {
      idempotencyKey = generateIdempotencyKey();
      confirmKeysRef.current.set(keyScope, idempotencyKey);
    }

    try {
      const response = await api.confirmTicket(
        {
          conversation_id: targetId,
          draft_version: targetVersion,
          confirmed: true,
          intent,
        },
        user.csrf_token,
        idempotencyKey,
      );
      if (selectedIdRef.current !== targetId) {
        await loadTickets();
        return;
      }
      setSubmittedResult(response);
      if (response.result_code === "created") {
        if (intent === "escalate" || category === "software") {
          setBanner({
            tone: "success",
            text: "Software issue escalated and assigned to IT Support.",
          });
        } else if (category === "access") {
          setBanner({
            tone: "success",
            text: "Application access request confirmed and routed for approval.",
          });
        } else {
          setBanner({
            tone: "success",
            text: "Equipment request confirmed and submitted for approval.",
          });
        }
      } else {
        setBanner({
          tone: "info",
          text: "You already hold this application access entitlement. No new ticket was created.",
        });
      }
      await Promise.all([loadConversationDetail(targetId), loadTickets()]);
    } catch (error) {
      if (selectedIdRef.current !== targetId) {
        return;
      }
      if (error instanceof ApiError && error.status === 409) {
        const refreshed = await loadConversationDetail(targetId);
        if (refreshed) {
          setBanner({
            tone: "warning",
            text: "This request was updated before confirmation completed. Review the latest details and try again.",
          });
        }
      } else {
        handleApiFailure(error, "Unable to confirm and submit the request.");
      }
    } finally {
      setConfirming(false);
    }
  }

  function handleApplySuggestion(prompt: string) {
    setMessageText(prompt);
    messageInputRef.current?.focus();
  }

  const canSendChat =
    activeConversation !== null &&
    (activeConversation.allowed_actions.includes("text") ||
      activeConversation.allowed_actions.includes("clarification"));
  const canFeedback =
    activeConversation !== null &&
    activeConversation.allowed_actions.includes("resolution_feedback");
  const canEdit = activeConversation !== null && activeConversation.allowed_actions.includes("edit");
  const canSubmit =
    activeConversation !== null && activeConversation.allowed_actions.includes("submit");
  const canEscalate =
    activeConversation !== null && activeConversation.allowed_actions.includes("escalate");
  const canCancel =
    activeConversation !== null && activeConversation.allowed_actions.includes("cancel");
  const canRetry =
    activeConversation !== null &&
    activeConversation.allowed_actions.includes("retry") &&
    activeConversation.pending_input !== null;
  const linkedTicketId =
    activeConversation?.ticket_id ??
    (submittedResult && submittedResult.conversation_id === selectedId
      ? submittedResult.ticket_id
      : null);

  const intakeHref = selectedId
    ? `/requests?conversation=${encodeURIComponent(selectedId)}`
    : "/requests";
  const ticketsHref = "/requests?tab=tickets";

  const filteredTickets =
    categoryFilter === "all"
      ? tickets
      : tickets.filter((ticket) => ticket.category === categoryFilter);
  const localTimeZone = getLocalTimeZoneLabel();
  const timeZoneNote = formatTimeZoneNote();

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Requester Workspace</h1>
          <p className="page-subtitle">
            Troubleshoot software issues, request equipment or application access, and track
            submitted tickets.
          </p>
        </div>
        <div className="action-group">
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => void handleNewConversation()}
            disabled={creatingConv}
          >
            {creatingConv ? "Creating..." : "New Request"}
          </button>
        </div>
      </div>

      <nav className="tabs" aria-label="Requester sections">
        <Link
          href={intakeHref}
          className="tab"
          aria-current={activeSection === "intake" ? "page" : undefined}
        >
          Request Chat
        </Link>
        <Link
          href={ticketsHref}
          className="tab"
          aria-current={activeSection === "tickets" ? "page" : undefined}
          onClick={() => void loadTickets()}
        >
          My Tickets ({tickets.length})
        </Link>
      </nav>

      {banner && (
        <div className={`notice notice-${banner.tone}`} role="status" aria-live="polite">
          <span>{banner.text}</span>
          {linkedTicketId && activeSection === "intake" && (
            <Link href={`/tickets/${linkedTicketId}?view=requester`} className="btn btn-sm">
              View ticket
            </Link>
          )}
        </div>
      )}

      {activeSection === "intake" ? (
        <div className="requester-grid">
          {/* Conversation Rail */}
          <section className="card" aria-label="Conversations">
            <div className="card-header">
              <h2>Conversations</h2>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => void loadConversations()}
                disabled={loadingList}
              >
                Refresh
              </button>
            </div>
            {loadingList && conversations.length === 0 ? (
              <div className="empty-state">Loading conversations...</div>
            ) : conversations.length === 0 ? (
              <div className="empty-state">
                <div className="empty-state-box">
                  <p className="empty-state-title">No conversations yet</p>
                  <p className="empty-state-desc">
                    Start a request to troubleshoot software, order equipment, or request
                    application access.
                  </p>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => void handleNewConversation()}
                    disabled={creatingConv}
                  >
                    New Request
                  </button>
                </div>
              </div>
            ) : (
              <ul className="conv-list">
                {conversations.map((item) => {
                  const meta = conversationMeta[item.conversation_id];
                  const title = meta?.title ?? `Conversation #${shortId(item.conversation_id)}`;
                  return (
                    <li key={item.conversation_id}>
                      <button
                        type="button"
                        className="conv-item-btn"
                        aria-current={item.conversation_id === selectedId ? "true" : undefined}
                        onClick={() => selectConversation(item.conversation_id)}
                      >
                        <span className="conv-item-title">{title}</span>
                        <span className="conv-item-meta">
                          <span className="mono">#{shortId(item.conversation_id)}</span>
                          <span title={`Created (${localTimeZone})`}>
                            Created{" "}
                            {formatLocalTimestamp(item.created_at, { includeTimeZone: false })}
                          </span>
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
            {conversations.length > 0 && (
              <div className="table-footnote">{timeZoneNote}</div>
            )}
          </section>

          {/* Primary Chat Canvas */}
          <section
            className="card chat-card"
            aria-label="Conversation transcript"
            data-draft-version={activeConversation?.draft_version ?? ""}
          >
            <div className="card-header">
              <div className="chat-header-title">
                {(() => {
                  const activeId = activeConversation?.conversation_id ?? selectedId;
                  const fallbackTitle = activeId ? `Conversation #${shortId(activeId)}` : "Select a conversation";
                  const displayTitle = activeConversation
                    ? deriveConversationTitle(activeConversation)
                    : activeId
                      ? conversationMeta[activeId]?.title ?? fallbackTitle
                      : fallbackTitle;
                  return (
                    <>
                      <h2>{displayTitle}</h2>
                      {activeId && displayTitle !== fallbackTitle && (
                        <span className="mono chat-header-sub">{fallbackTitle}</span>
                      )}
                    </>
                  );
                })()}
              </div>
              {activeConversation && (
                <div className="action-group">
                  <StatusBadge
                    label={formatPhase(activeConversation.phase)}
                    tone={statusTone(activeConversation.phase)}
                    dot
                  />
                </div>
              )}
            </div>

            {loadingDetail ? (
              <div className="empty-state" role="status" aria-live="polite">
                Loading conversation...
              </div>
            ) : !activeConversation ? (
              <div className="empty-state">
                {selectedId ? (
                  <div className="stack" style={{ alignItems: "center" }}>
                    <span>Unable to display this conversation.</span>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => void loadConversationDetail(selectedId)}
                    >
                      Retry loading
                    </button>
                  </div>
                ) : (
                  "Select a conversation or start a new request to begin."
                )}
              </div>
            ) : (
              <>
                {linkedTicketId && (
                  <div
                    className="notice notice-success"
                    style={{ margin: "12px 16px 0" }}
                    role="status"
                  >
                    <span>
                      Submitted ticket <span className="mono">#{shortId(linkedTicketId)}</span>
                    </span>
                    <Link
                      href={`/tickets/${linkedTicketId}?view=requester`}
                      className="btn btn-sm btn-primary"
                    >
                      Open ticket
                    </Link>
                  </div>
                )}

                <div className="chat-messages" aria-live="polite">
                  {activeConversation.messages.length === 0 ? (
                    <div className="chat-welcome">
                      <div className="chat-welcome-head">
                        <h3>How can IT Service Desk help?</h3>
                        <p>
                          Select a suggestion below to prefill your message, or describe your
                          request directly. Nothing is sent until you click Send.
                        </p>
                      </div>
                      {canSendChat && (
                        <div className="suggestion-grid" aria-label="Request suggestions">
                          {REQUEST_SUGGESTIONS.map((item) => (
                            <button
                              key={item.category}
                              type="button"
                              className="suggestion-card"
                              onClick={() => handleApplySuggestion(item.prompt)}
                              disabled={sendingTurn || confirming || staleDisplay}
                            >
                              <span className="suggestion-kicker">{item.kicker}</span>
                              <span className="suggestion-title">{item.title}</span>
                              <span className="suggestion-sample">{item.prompt}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  ) : (
                    activeConversation.messages.map((msg) => (
                      <article key={msg.sequence} className={`message message-${msg.speaker}`}>
                        <div className="message-speaker">
                          {msg.speaker === "requester"
                            ? "You"
                            : msg.speaker === "agent"
                              ? "Service Desk Agent"
                              : "System"}
                        </div>
                        <div className="message-body">{msg.text}</div>
                        {msg.citations.length > 0 && (
                          <div className="citation-chips" aria-label="Cited knowledge sources">
                            {msg.citations.map((cid, idx) => {
                              const unresolvable =
                                Boolean(unresolvedCitations[cid]) ||
                                parseCitationRef(cid).kind === "unresolvable";
                              const label = formatCitationChipLabel(idx, cid, citationMeta[cid]);
                              if (unresolvable) {
                                return (
                                  <span
                                    key={cid}
                                    className="citation-fallback"
                                    title="Source passage is not currently available in the knowledge base."
                                  >
                                    {label}
                                  </span>
                                );
                              }
                              return (
                                <button
                                  key={cid}
                                  type="button"
                                  className={`citation-chip${
                                    selectedCitationId === cid ? " citation-chip-active" : ""
                                  }`}
                                  onClick={() =>
                                    setSelectedCitationId((prev) => (prev === cid ? null : cid))
                                  }
                                >
                                  {label}
                                </button>
                              );
                            })}
                          </div>
                        )}
                      </article>
                    ))
                  )}
                </div>

                {canFeedback && (
                  <div className="feedback-bar" role="region" aria-label="Resolution feedback">
                    <span className="feedback-prompt">
                      Did these troubleshooting steps resolve your issue?
                    </span>
                    <div className="action-group">
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={() => void handleResolutionFeedback(true)}
                        disabled={sendingTurn || confirming || staleDisplay}
                      >
                        {sendingTurn ? "Saving..." : "Yes, issue resolved"}
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => void handleResolutionFeedback(false)}
                        disabled={sendingTurn || confirming || staleDisplay}
                      >
                        No, escalate to IT Support
                      </button>
                    </div>
                  </div>
                )}

                <div className="chat-composer">
                  {canRetry ? (
                    <div className="action-row">
                      <span className="muted">A previous turn is awaiting retry.</span>
                      <button
                        type="button"
                        className="btn btn-primary"
                        onClick={() => void handleRetryPending()}
                        disabled={sendingTurn || confirming}
                      >
                        {sendingTurn ? "Retrying..." : "Retry pending message"}
                      </button>
                    </div>
                  ) : editMode && canEdit ? (
                    <form onSubmit={handleSubmitEdit}>
                      <div className="field" style={{ marginBottom: 10 }}>
                        <label htmlFor="edit-draft-input">
                          Describe what you want to change in this request
                        </label>
                        <textarea
                          id="edit-draft-input"
                          className="textarea"
                          value={editText}
                          onChange={(e) => setEditText(e.target.value)}
                          placeholder="For example: Change quantity to 2 headsets, or update the software environment."
                          disabled={sendingTurn || confirming}
                          required
                        />
                      </div>
                      <div className="action-row">
                        <button
                          type="button"
                          className="btn"
                          onClick={() => {
                            setEditMode(false);
                            setEditText("");
                          }}
                          disabled={sendingTurn || confirming}
                        >
                          Back to request
                        </button>
                        <button
                          type="submit"
                          className="btn btn-primary"
                          disabled={sendingTurn || confirming || !editText.trim()}
                        >
                          {sendingTurn ? "Updating request..." : "Update request"}
                        </button>
                      </div>
                    </form>
                  ) : canSendChat ? (
                    <form onSubmit={handleSendMessage}>
                      <div className="field" style={{ marginBottom: 10 }}>
                        <label htmlFor="intake-message-input">
                          {activeConversation.draft
                            ? "Clarification or additional details"
                            : "Describe your request"}
                        </label>
                        <textarea
                          id="intake-message-input"
                          ref={messageInputRef}
                          className="textarea"
                          value={messageText}
                          onChange={(e) => setMessageText(e.target.value)}
                          placeholder="Describe a software issue, equipment need, or application access request..."
                          disabled={sendingTurn || confirming}
                          required
                        />
                      </div>
                      <div className="action-row">
                        <div>
                          {canCancel && (
                            <button
                              type="button"
                              className="btn btn-danger btn-sm"
                              onClick={() => void handleCancelDraft()}
                              disabled={sendingTurn || confirming}
                            >
                              Cancel request
                            </button>
                          )}
                        </div>
                        <button
                          type="submit"
                          className="btn btn-primary"
                          disabled={sendingTurn || confirming || !messageText.trim()}
                        >
                          {sendingTurn ? "Sending..." : "Send"}
                        </button>
                      </div>
                    </form>
                  ) : activeConversation.phase === "ready_to_submit" ||
                    activeConversation.phase === "ready_to_escalate" ? (
                    <div className="action-row">
                      <span className="muted">
                        {activeConversation.phase === "ready_to_escalate"
                          ? "Review the Request Draft before escalating to IT Support."
                          : "Review the Request Draft before submitting your request."}
                      </span>
                      <div className="action-group">
                        {canEdit && (
                          <button
                            type="button"
                            className="btn"
                            onClick={() => setEditMode(true)}
                            disabled={confirming || sendingTurn}
                          >
                            Edit details
                          </button>
                        )}
                        {canCancel && (
                          <button
                            type="button"
                            className="btn btn-danger"
                            onClick={() => void handleCancelDraft()}
                            disabled={confirming || sendingTurn}
                          >
                            Cancel request
                          </button>
                        )}
                      </div>
                    </div>
                  ) : (
                    <div className="muted">
                      This conversation is {formatPhase(activeConversation.phase).toLowerCase()}.
                    </div>
                  )}
                </div>
              </>
            )}
          </section>

          {/* Right Rail: Request Draft & Citation Inspector */}
          <aside className="stack" aria-label="Request Draft">
            <section className="card">
              <div className="card-header">
                <h2>Request Draft</h2>
              </div>
              <div className="card-body">
                {loadingDetail ? (
                  <p className="muted" style={{ margin: 0 }}>
                    Loading request draft...
                  </p>
                ) : !activeConversation || !activeConversation.draft ? (
                  <div className="preview-guide">
                    <p>
                      Request details, priority, and service targets (SLA) will appear here once
                      you describe what you need.
                    </p>
                    <ol className="preview-steps">
                      <li>
                        <span className="preview-step-num" aria-hidden="true">1</span>
                        <span>Describe a software issue, equipment item, or application access need.</span>
                      </li>
                      <li>
                        <span className="preview-step-num" aria-hidden="true">2</span>
                        <span>Review cited troubleshooting guidance or answer any missing fields.</span>
                      </li>
                      <li>
                        <span className="preview-step-num" aria-hidden="true">3</span>
                        <span>Explicitly confirm before any ticket or escalation is created.</span>
                      </li>
                    </ol>
                  </div>
                ) : (
                  <div className="stack">
                    <dl className="kv-list">
                      <dt>Category</dt>
                      <dd>{formatCategory(activeConversation.draft.category)}</dd>
                      {activeConversation.draft.item && (
                        <>
                          <dt>Equipment item</dt>
                          <dd>{activeConversation.draft.item}</dd>
                        </>
                      )}
                      {activeConversation.draft.quantity !== null && (
                        <>
                          <dt>Quantity</dt>
                          <dd>{activeConversation.draft.quantity}</dd>
                        </>
                      )}
                      {activeConversation.draft.application_name && (
                        <>
                          <dt>Application</dt>
                          <dd>{activeConversation.draft.application_name}</dd>
                        </>
                      )}
                      {activeConversation.draft.level && (
                        <>
                          <dt>Access level</dt>
                          <dd>{formatAccessLevel(activeConversation.draft.level)}</dd>
                        </>
                      )}
                      {activeConversation.draft.product && (
                        <>
                          <dt>Software product</dt>
                          <dd>{activeConversation.draft.product}</dd>
                        </>
                      )}
                      {activeConversation.draft.symptoms && (
                        <>
                          <dt>Reported symptoms</dt>
                          <dd>{activeConversation.draft.symptoms}</dd>
                        </>
                      )}
                      {activeConversation.draft.environment && (
                        <>
                          <dt>Environment</dt>
                          <dd>{activeConversation.draft.environment}</dd>
                        </>
                      )}
                      {activeConversation.draft.justification && (
                        <>
                          <dt>Business justification</dt>
                          <dd>{activeConversation.draft.justification}</dd>
                        </>
                      )}
                      <dt>Priority</dt>
                      <dd>
                        <StatusBadge
                          label={formatPriority(activeConversation.draft.priority)}
                          tone={priorityTone(activeConversation.draft.priority)}
                        />
                        <div className="field-hint">
                          {formatPriorityDescription(activeConversation.draft.priority)}
                        </div>
                      </dd>
                      <dt>{SLA_SECTION_LABEL}</dt>
                      <dd>
                        <div className="sla-inline-stack">
                          <div className="sla-inline-row" title={FIRST_RESPONSE_HELP}>
                            <span className="info-hint">
                              First response within{" "}
                              {formatDurationHours(activeConversation.draft.response_hours)}
                            </span>
                          </div>
                          <div className="sla-inline-row" title={FINAL_DISPOSITION_HELP}>
                            <span className="info-hint">
                              Final outcome within{" "}
                              {formatDurationHours(activeConversation.draft.disposition_hours)}
                            </span>
                          </div>
                        </div>
                      </dd>
                    </dl>

                    {activeConversation.missing_fields.length > 0 && (
                      <div>
                        <div className="section-label">Missing information</div>
                        <div className="action-group">
                          {activeConversation.missing_fields.map((field) => (
                            <StatusBadge
                              key={field}
                              label={formatFieldName(field)}
                              tone="warning"
                            />
                          ))}
                        </div>
                      </div>
                    )}

                    {(canSubmit || canEscalate) && (
                      <div className="stack" style={{ gap: 8 }}>
                        {canSubmit && (
                          <button
                            type="button"
                            className="btn btn-primary"
                            onClick={() => void handleConfirm("submit")}
                            disabled={confirming || sendingTurn || staleDisplay}
                          >
                            {confirming ? "Submitting..." : "Confirm and submit"}
                          </button>
                        )}
                        {canEscalate && (
                          <button
                            type="button"
                            className="btn btn-primary"
                            onClick={() => void handleConfirm("escalate")}
                            disabled={confirming || sendingTurn || staleDisplay}
                          >
                            {confirming ? "Escalating..." : "Confirm and escalate"}
                          </button>
                        )}
                        <div className="action-group">
                          {canEdit && (
                            <button
                              type="button"
                              className="btn btn-sm"
                              style={{ flex: 1 }}
                              onClick={() => setEditMode(true)}
                              disabled={confirming || sendingTurn || staleDisplay}
                            >
                              Edit details
                            </button>
                          )}
                          {canCancel && (
                            <button
                              type="button"
                              className="btn btn-danger btn-sm"
                              style={{ flex: 1 }}
                              onClick={() => void handleCancelDraft()}
                              disabled={confirming || sendingTurn || staleDisplay}
                            >
                              Cancel request
                            </button>
                          )}
                        </div>
                      </div>
                    )}

                    {linkedTicketId && (
                      <Link
                        href={`/tickets/${linkedTicketId}?view=requester`}
                        className="btn"
                        style={{ width: "100%" }}
                      >
                        View ticket #{shortId(linkedTicketId)}
                      </Link>
                    )}
                  </div>
                )}
              </div>
            </section>

            <CitationInspector
              chunkId={selectedCitationId}
              onClose={() => setSelectedCitationId(null)}
            />
          </aside>
        </div>
      ) : (
        /* Owned Tickets Table */
        <section className="card" aria-label="My submitted tickets">
          <div className="card-header">
            <div className="action-group">
              <h2>My Tickets</h2>
              <div className="filter-pills" role="group" aria-label="Filter by category">
                {(["all", "software", "equipment", "access"] as const).map((cat) => (
                  <button
                    key={cat}
                    type="button"
                    className={`filter-pill${categoryFilter === cat ? " filter-pill-active" : ""}`}
                    onClick={() => setCategoryFilter(cat)}
                  >
                    {cat === "all" ? "All" : formatCategory(cat)}
                  </button>
                ))}
              </div>
            </div>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => void loadTickets()}
              disabled={loadingTickets}
            >
              Refresh
            </button>
          </div>
          {loadingTickets ? (
            <div className="empty-state">Loading tickets...</div>
          ) : filteredTickets.length === 0 ? (
            <div className="empty-state">
              <div className="empty-state-box">
                <p className="empty-state-title">
                  {tickets.length === 0 ? "No submitted tickets yet" : "No matching tickets"}
                </p>
                <p className="empty-state-desc">
                  {tickets.length === 0
                    ? "Confirmed equipment, application access, and escalated software tickets will appear here."
                    : "Try switching the category filter to view your other tickets."}
                </p>
                {tickets.length === 0 && (
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => void handleNewConversation()}
                    disabled={creatingConv}
                  >
                    New Request
                  </button>
                )}
              </div>
            </div>
          ) : (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Ticket</th>
                    <th>Category</th>
                    <th>Status</th>
                    <th>Priority</th>
                    <th title={FINAL_DISPOSITION_HELP}>{FINAL_DISPOSITION_LABEL}</th>
                    <th>Last updated</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {filteredTickets.map((ticket) => {
                    const closed = isTerminalTicketStatus(ticket.status);
                    return (
                      <tr key={ticket.ticket_id}>
                        <td className="mono">#{shortId(ticket.ticket_id)}</td>
                        <td>
                          <span className="category-tag">{formatCategory(ticket.category)}</span>
                        </td>
                        <td>
                          <StatusBadge
                            label={ticket.status}
                            tone={statusTone(ticket.status)}
                            dot
                          />
                        </td>
                        <td>
                          <StatusBadge
                            label={formatPriority(ticket.priority)}
                            tone={priorityTone(ticket.priority)}
                          />
                        </td>
                        <td>
                          {closed ? (
                            <span
                              className="muted"
                              title="Ticket closed — open details to view historical service targets."
                            >
                              —
                            </span>
                          ) : (
                            <span className="mono" title={FINAL_DISPOSITION_HELP}>
                              {formatLocalTimestamp(ticket.disposition_due_at, {
                                includeTimeZone: false,
                              })}
                            </span>
                          )}
                        </td>
                        <td className="mono">
                          {formatLocalTimestamp(ticket.updated_at, { includeTimeZone: false })}
                        </td>
                        <td>
                          <Link
                            href={`/tickets/${ticket.ticket_id}?view=requester`}
                            className="btn btn-sm"
                          >
                            View details
                          </Link>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              <div className="table-footnote">{timeZoneNote}</div>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
