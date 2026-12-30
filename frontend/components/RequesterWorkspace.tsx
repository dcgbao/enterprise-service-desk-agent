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
  formatCategory,
  formatFieldName,
  formatPhase,
  formatUtcTimestamp,
  priorityTone,
  shortId,
  statusTone,
} from "../lib/format";
import type {
  ConfirmTicketResponse,
  ConversationInfo,
  ConversationView,
  TicketSummary,
  TurnRequest,
} from "../lib/types";
import { useAuth } from "./AuthProvider";
import { StatusBadge } from "./StatusBadge";

type RequesterSection = "intake" | "tickets";

export function RequesterWorkspace() {
  const { user, handleUnauthorized } = useAuth();
  const searchParams = useSearchParams();
  const queryConvId = searchParams.get("conversation");
  const activeSection: RequesterSection = searchParams.get("tab") === "tickets" ? "tickets" : "intake";

  const [conversations, setConversations] = useState<ConversationInfo[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(queryConvId);
  const [conversation, setConversation] = useState<ConversationView | null>(null);
  const [tickets, setTickets] = useState<TicketSummary[]>([]);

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

      setConversation((prev) =>
        selectedIdRef.current === targetId ? mergeConversationTurn(prev, response) : prev,
      );
      if (!response.pending_input && !response.allowed_actions.includes("retry")) {
        pendingTurnRef.current = null;
      }
      if (response.outcome && !["preview", "clarify", "closed"].includes(response.outcome)) {
        setBanner({
          tone: "warning",
          text: response.allowed_actions.includes("retry")
            ? "The turn did not complete. Retry the pending message to continue."
            : "The intake turn could not be completed automatically. Review the response and try again.",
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
      activeConversation.draft !== null && activeConversation.allowed_actions.includes("clarification")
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
    if (!activeConversation || !activeConversation.pending_input || sendingTurn || confirming) return;
    await dispatchTurn(activeConversation.pending_input, true, () => {});
  }

  async function handleConfirmSubmit() {
    if (!user || !activeConversation || confirming || sendingTurn) return;
    const targetId = activeConversation.conversation_id;
    const targetVersion = activeConversation.draft_version;
    if (selectedIdRef.current !== targetId) return;

    setConfirming(true);
    setBanner(null);

    const keyScope = `${targetId}:${targetVersion}`;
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
          intent: "submit",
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
        setBanner({
          tone: "success",
          text: "Equipment request confirmed and submitted for approval.",
        });
      } else {
        setBanner({
          tone: "info",
          text: "This access is already held. No new ticket was created.",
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
            text: "This draft version is no longer current. The latest preview has been loaded.",
          });
        }
      } else {
        handleApiFailure(error, "Unable to confirm and submit the request.");
      }
    } finally {
      setConfirming(false);
    }
  }

  const canSendChat =
    activeConversation !== null &&
    (activeConversation.allowed_actions.includes("text") ||
      activeConversation.allowed_actions.includes("clarification"));
  const canEdit = activeConversation !== null && activeConversation.allowed_actions.includes("edit");
  const canSubmit =
    activeConversation !== null && activeConversation.allowed_actions.includes("submit");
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

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Requester Workspace</h1>
          <p className="page-subtitle">
            Start an intake conversation, confirm equipment details, and track submitted tickets.
          </p>
        </div>
        <div className="action-group">
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => void handleNewConversation()}
            disabled={creatingConv}
          >
            {creatingConv ? "Creating..." : "New request"}
          </button>
        </div>
      </div>

      <nav className="tabs" aria-label="Requester sections">
        <Link
          href={intakeHref}
          className="tab"
          aria-current={activeSection === "intake" ? "page" : undefined}
        >
          Intake Chat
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
          {/* Conversation List */}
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
                <p style={{ marginTop: 0 }}>No conversations yet.</p>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={() => void handleNewConversation()}
                  disabled={creatingConv}
                >
                  Start conversation
                </button>
              </div>
            ) : (
              <ul className="conv-list">
                {conversations.map((item) => (
                  <li key={item.conversation_id}>
                    <button
                      type="button"
                      className="conv-item-btn"
                      aria-current={item.conversation_id === selectedId ? "true" : undefined}
                      onClick={() => selectConversation(item.conversation_id)}
                    >
                      <span className="mono">#{shortId(item.conversation_id)}</span>
                      <span className="muted" style={{ fontSize: 12 }}>
                        {formatUtcTimestamp(item.created_at)}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </section>

          {/* Active Chat */}
          <section className="card" aria-label="Conversation transcript">
            <div className="card-header">
              <div>
                <h2>
                  {activeConversation
                    ? `Conversation #${shortId(activeConversation.conversation_id)}`
                    : selectedId
                      ? `Conversation #${shortId(selectedId)}`
                      : "Select a conversation"}
                </h2>
              </div>
              {activeConversation && (
                <div className="action-group">
                  <StatusBadge
                    label={formatPhase(activeConversation.phase)}
                    tone={statusTone(activeConversation.phase)}
                  />
                  <span className="badge">Draft v{activeConversation.draft_version}</span>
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
                  "Select an existing conversation or start a new request to begin intake."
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
                    <div className="empty-state">
                      Describe the equipment you need, the quantity (1–5), and the business reason.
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
                        <div>{msg.text}</div>
                      </article>
                    ))
                  )}
                </div>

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
                          Describe changes to the draft (replaces the current preview)
                        </label>
                        <textarea
                          id="edit-draft-input"
                          className="textarea"
                          value={editText}
                          onChange={(e) => setEditText(e.target.value)}
                          placeholder="For example: Change quantity to 2 headsets for client onboarding."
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
                          Back to preview
                        </button>
                        <button
                          type="submit"
                          className="btn btn-primary"
                          disabled={sendingTurn || confirming || !editText.trim()}
                        >
                          {sendingTurn ? "Updating draft..." : "Update draft"}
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
                          className="textarea"
                          value={messageText}
                          onChange={(e) => setMessageText(e.target.value)}
                          placeholder="Example: I need 1 headset for customer support calls."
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
                  ) : activeConversation.phase === "ready_to_submit" ? (
                    <div className="action-row">
                      <span className="muted">
                        Review the draft preview before confirming submission.
                      </span>
                      <div className="action-group">
                        {canEdit && (
                          <button
                            type="button"
                            className="btn"
                            onClick={() => setEditMode(true)}
                            disabled={confirming || sendingTurn}
                          >
                            Edit draft
                          </button>
                        )}
                        {canCancel && (
                          <button
                            type="button"
                            className="btn btn-danger"
                            onClick={() => void handleCancelDraft()}
                            disabled={confirming || sendingTurn}
                          >
                            Cancel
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

          {/* Authoritative Draft Preview */}
          <aside className="card" aria-label="Draft preview">
            <div className="card-header">
              <h2>Draft Preview</h2>
              {activeConversation && <span className="mono">v{activeConversation.draft_version}</span>}
            </div>
            <div className="card-body">
              {loadingDetail ? (
                <p className="muted" style={{ margin: 0 }}>
                  Loading draft preview...
                </p>
              ) : !activeConversation || !activeConversation.draft ? (
                <p className="muted" style={{ margin: 0 }}>
                  Draft details will appear here once intake extracts your request.
                </p>
              ) : (
                <div className="stack">
                  <dl className="kv-list">
                    <dt>Category</dt>
                    <dd>{formatCategory(activeConversation.draft.category)}</dd>
                    {activeConversation.draft.item && (
                      <>
                        <dt>Item</dt>
                        <dd>{activeConversation.draft.item}</dd>
                      </>
                    )}
                    {activeConversation.draft.quantity !== null && (
                      <>
                        <dt>Quantity</dt>
                        <dd>{activeConversation.draft.quantity}</dd>
                      </>
                    )}
                    {activeConversation.draft.justification && (
                      <>
                        <dt>Justification</dt>
                        <dd>{activeConversation.draft.justification}</dd>
                      </>
                    )}
                    <dt>Derived priority</dt>
                    <dd>
                      <StatusBadge
                        label={activeConversation.draft.priority}
                        tone={priorityTone(activeConversation.draft.priority)}
                      />
                    </dd>
                    <dt>SLA targets</dt>
                    <dd>
                      {activeConversation.draft.response_hours} h response /{" "}
                      {activeConversation.draft.disposition_hours} h disposition
                    </dd>
                  </dl>

                  {activeConversation.missing_fields.length > 0 && (
                    <div>
                      <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                        Missing information
                      </div>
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

                  {canSubmit && (
                    <div className="stack" style={{ gap: 8 }}>
                      <button
                        type="button"
                        className="btn btn-primary"
                        onClick={() => void handleConfirmSubmit()}
                        disabled={confirming || sendingTurn || staleDisplay}
                      >
                        {confirming ? "Submitting..." : "Confirm and submit"}
                      </button>
                      <div className="action-group">
                        {canEdit && (
                          <button
                            type="button"
                            className="btn btn-sm"
                            style={{ flex: 1 }}
                            onClick={() => setEditMode(true)}
                            disabled={confirming || sendingTurn || staleDisplay}
                          >
                            Edit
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
                            Cancel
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
          </aside>
        </div>
      ) : (
        /* Owned Tickets Table */
        <section className="card" aria-label="My submitted tickets">
          <div className="card-header">
            <h2>My Tickets</h2>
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
          ) : tickets.length === 0 ? (
            <div className="empty-state">You have not submitted any tickets yet.</div>
          ) : (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Ticket</th>
                    <th>Category</th>
                    <th>Status</th>
                    <th>Priority</th>
                    <th>Revision</th>
                    <th>Response / Disposition Target</th>
                    <th>Updated</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {tickets.map((ticket) => (
                    <tr key={ticket.ticket_id}>
                      <td className="mono">#{shortId(ticket.ticket_id)}</td>
                      <td>{formatCategory(ticket.category)}</td>
                      <td>
                        <StatusBadge label={ticket.status} tone={statusTone(ticket.status)} />
                      </td>
                      <td>
                        <StatusBadge
                          label={ticket.priority}
                          tone={priorityTone(ticket.priority)}
                        />
                      </td>
                      <td className="mono">
                        Rev {ticket.revision} (v{ticket.ticket_version})
                      </td>
                      <td className="mono">
                        <div>{formatUtcTimestamp(ticket.response_due_at)}</div>
                        <div className="muted">{formatUtcTimestamp(ticket.disposition_due_at)}</div>
                      </td>
                      <td className="mono">{formatUtcTimestamp(ticket.updated_at)}</td>
                      <td>
                        <Link
                          href={`/tickets/${ticket.ticket_id}?view=requester`}
                          className="btn btn-sm"
                        >
                          Details
                        </Link>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
