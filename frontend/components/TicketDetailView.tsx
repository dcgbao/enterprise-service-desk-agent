"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import {
  ApiError,
  api,
  describeApiError,
  generateIdempotencyKey,
  isApprovalDetail,
} from "../lib/api";
import {
  formatAccessLevel,
  formatCategory,
  formatCitationChipLabel,
  formatLocalTimestamp,
  formatPriority,
  formatPriorityDescription,
  formatStatusTransition,
  formatTicketAction,
  formatTimelineAction,
  formatTimeZoneNote,
  isTerminalTicketStatus,
  parseCitationRef,
  priorityTone,
  shortId,
  statusTone,
} from "../lib/format";
import type {
  AccessLevel,
  KnowledgePassage,
  ReviseTicketRequest,
  SupportActionName,
  SupportActionRequest,
  TicketDetail,
  TicketViewScope,
} from "../lib/types";
import { useAuth } from "./AuthProvider";
import { CitationInspector } from "./CitationInspector";
import { ServiceTargetsPanel } from "./ServiceTargetsPanel";
import { StatusBadge } from "./StatusBadge";

const NOTE_REQUIRED_ACTIONS = new Set<SupportActionName>([
  "record_work",
  "resolve",
  "close_failed",
]);

export function TicketDetailView({ ticketId }: { ticketId: string }) {
  const { user, handleUnauthorized } = useAuth();
  const router = useRouter();
  const searchParams = useSearchParams();
  const requestedView = searchParams.get("view");
  const viewScope: TicketViewScope | "approval" | undefined =
    requestedView === "requester" ||
    requestedView === "support" ||
    requestedView === "approval"
      ? requestedView
      : undefined;

  const [detail, setDetail] = useState<TicketDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [redirectingApproval, setRedirectingApproval] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [acting, setActing] = useState<SupportActionName | null>(null);
  const [supportNote, setSupportNote] = useState("");
  const [selectedCitationId, setSelectedCitationId] = useState<string | null>(null);
  const [citationMeta, setCitationMeta] = useState<Record<string, KnowledgePassage>>({});
  const [unresolvedCitations, setUnresolvedCitations] = useState<Record<string, true>>({});
  const fetchedCitationsRef = useRef<Set<string>>(new Set());

  // Requester revision form state
  const [revising, setRevising] = useState(false);
  const [submittingRevision, setSubmittingRevision] = useState(false);
  const [revQuantity, setRevQuantity] = useState<string>("1");
  const [revLevel, setRevLevel] = useState<AccessLevel>("read_only");
  const [revJustification, setRevJustification] = useState("");

  const [banner, setBanner] = useState<{
    tone: "info" | "success" | "warning" | "danger";
    text: string;
  } | null>(null);

  const actionKeysRef = useRef<Map<string, string>>(new Map());
  const requestIdRef = useRef(0);

  const syncRevisionForm = useCallback((data: TicketDetail) => {
    if (data.quantity !== null) {
      setRevQuantity(String(data.quantity));
    }
    if (data.level === "read_only" || data.level === "edit") {
      setRevLevel(data.level);
    }
    setRevJustification(data.justification ?? "");
  }, []);

  const loadDetail = useCallback(
    async ({ clearBanner = false } = {}): Promise<boolean> => {
      const requestId = ++requestIdRef.current;
      setLoading(true);
      setLoadFailed(false);
      setRedirectingApproval(false);
      if (clearBanner) {
        setBanner(null);
      }
      try {
        const data = await api.getTicket(ticketId, viewScope);
        if (requestIdRef.current !== requestId) return false;
        if (isApprovalDetail(data)) {
          // Approver-only ticket projections route to the dedicated approval review without touching ticket-only fields.
          setDetail(null);
          setRedirectingApproval(true);
          router.replace(`/approvals/${encodeURIComponent(data.approval_id)}`);
          return true;
        }
        setDetail(data);
        syncRevisionForm(data);
        if (!data.allowed_actions.includes("revise")) {
          setRevising(false);
        }
        return true;
      } catch (err) {
        if (requestIdRef.current !== requestId) return false;
        if (err instanceof ApiError && err.status === 401) {
          handleUnauthorized();
          return false;
        }
        setDetail(null);
        setLoadFailed(true);
        setBanner({
          tone: "danger",
          text: describeApiError(err, "Unable to load ticket details."),
        });
        return false;
      } finally {
        if (requestIdRef.current === requestId) {
          setLoading(false);
        }
      }
    },
    [ticketId, viewScope, handleUnauthorized, router, syncRevisionForm],
  );

  useEffect(() => {
    if (user) {
      void loadDetail({ clearBanner: true });
    }
  }, [user, loadDetail]);

  useEffect(() => {
    if (!user || !detail || detail.source_ids.length === 0) return;
    const missing = detail.source_ids.filter((id) => !fetchedCitationsRef.current.has(id));
    if (missing.length === 0) return;
    const resolvable: string[] = [];
    const immediatelyUnresolved: Record<string, true> = {};
    for (const id of missing) {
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
  }, [user, detail]);

  async function handleSupportAction(action: SupportActionName) {
    if (!user || !detail || acting || loading) return;
    const trimmedNote = supportNote.trim();
    if (NOTE_REQUIRED_ACTIONS.has(action) && !trimmedNote) {
      setBanner({
        tone: "danger",
        text: `Provide a note before choosing "${formatTicketAction(action, detail.category)}".`,
      });
      return;
    }

    setActing(action);
    setBanner(null);

    const includeNote = NOTE_REQUIRED_ACTIONS.has(action);
    const payload: SupportActionRequest = {
      action,
      revision: detail.revision,
      ticket_version: detail.ticket_version,
      ...(includeNote ? { note: trimmedNote } : {}),
    };

    const keyScope = `${detail.ticket_id}:${action}:${detail.revision}:${detail.ticket_version}:${includeNote ? trimmedNote : ""}`;
    let idempotencyKey = actionKeysRef.current.get(keyScope);
    if (!idempotencyKey) {
      idempotencyKey = generateIdempotencyKey();
      actionKeysRef.current.set(keyScope, idempotencyKey);
    }

    try {
      const result = await api.performSupportAction(
        detail.ticket_id,
        payload,
        user.csrf_token,
        idempotencyKey,
      );

      if (includeNote) {
        setSupportNote("");
      }

      if (result.result_code === "reapproval_required") {
        setBanner({
          tone: "warning",
          text: "Approval authority changed before start. Ticket returned to Pending approval for fresh decision.",
        });
        setDetail(null);
        return;
      }

      const refreshed = await loadDetail();
      if (refreshed) {
        if (result.result_code === "in_progress") {
          setBanner({
            tone: "info",
            text:
              action === "retry"
                ? "Fulfillment retry initiated."
                : detail.category === "software"
                  ? "Work started on this software ticket."
                  : "Equipment fulfillment started.",
          });
        } else if (result.result_code === "fulfilled") {
          setBanner({
            tone: "success",
            text:
              detail.category === "equipment"
                ? "Equipment allocated and ticket marked Fulfilled."
                : "Request verified and marked Fulfilled.",
          });
        } else if (result.result_code === "work_recorded") {
          setBanner({ tone: "info", text: "Work note recorded on the ticket timeline." });
        } else if (result.result_code === "resolved") {
          setBanner({ tone: "success", text: "Software ticket marked Resolved." });
        } else if (result.result_code === "failed") {
          setBanner({ tone: "warning", text: "Ticket closed as Failed." });
        } else if (result.result_code === "needs_attention") {
          setBanner({
            tone: "warning",
            text: "Fulfillment could not be completed. Ticket is in Needs attention for follow-up.",
          });
        }
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        handleUnauthorized();
        return;
      }
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await loadDetail();
        if (refreshed) {
          setBanner({
            tone: "warning",
            text: "This ticket changed before your action completed. The latest state has been loaded.",
          });
        }
      } else {
        setBanner({
          tone: "danger",
          text: describeApiError(err, "Unable to complete support action."),
        });
      }
    } finally {
      setActing(null);
    }
  }

  async function handleSubmitRevision(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!user || !detail || submittingRevision || loading) return;

    const trimmedJust = revJustification.trim();
    if (!trimmedJust) {
      setBanner({ tone: "danger", text: "Business justification cannot be empty." });
      return;
    }

    const patch: ReviseTicketRequest = {
      revision: detail.revision,
      ticket_version: detail.ticket_version,
    };
    let changed = false;

    if (detail.category === "equipment") {
      const parsedQty = Number.parseInt(revQuantity, 10);
      if (!Number.isInteger(parsedQty) || parsedQty < 1 || parsedQty > 5) {
        setBanner({ tone: "danger", text: "Quantity must be an integer between 1 and 5." });
        return;
      }
      if (parsedQty !== detail.quantity) {
        patch.quantity = parsedQty;
        changed = true;
      }
    } else if (detail.category === "access") {
      if (revLevel !== detail.level) {
        patch.level = revLevel;
        changed = true;
      }
    }

    if (trimmedJust !== (detail.justification ?? "").trim()) {
      patch.justification = trimmedJust;
      changed = true;
    }

    if (!changed) {
      setBanner({
        tone: "warning",
        text: "Change at least one field before submitting a revision.",
      });
      return;
    }

    setSubmittingRevision(true);
    setBanner(null);

    const keyScope = `${detail.ticket_id}:revise:${detail.revision}:${detail.ticket_version}:${JSON.stringify(patch)}`;
    let idempotencyKey = actionKeysRef.current.get(keyScope);
    if (!idempotencyKey) {
      idempotencyKey = generateIdempotencyKey();
      actionKeysRef.current.set(keyScope, idempotencyKey);
    }

    try {
      const result = await api.reviseTicket(
        detail.ticket_id,
        patch,
        user.csrf_token,
        idempotencyKey,
      );
      setRevising(false);
      const refreshed = await loadDetail();
      if (refreshed) {
        setBanner({
          tone: result.result_code === "revised" ? "success" : "warning",
          text:
            result.result_code === "revised"
              ? `Revision ${result.revision} saved and routed for fresh approval.`
              : `Revision ${result.revision} saved. Ticket moved to Needs attention.`,
        });
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        handleUnauthorized();
        return;
      }
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await loadDetail();
        if (refreshed) {
          setBanner({
            tone: "warning",
            text: "This ticket changed before your revision was accepted. The latest state has been loaded.",
          });
        }
      } else {
        setBanner({
          tone: "danger",
          text: describeApiError(err, "Unable to revise this ticket."),
        });
      }
    } finally {
      setSubmittingRevision(false);
    }
  }

  const effectiveView = detail?.view ?? (viewScope === "support" ? "support" : "requester");
  const backHref = effectiveView === "support" ? "/support" : "/requests?tab=tickets";
  const backLabel =
    effectiveView === "support" ? "← Back to IT Support Queue" : "← Back to My Tickets";

  const supportAllowed = detail?.view === "support" ? detail.allowed_actions : [];
  const showSupportNoteBox = supportAllowed.some((action) =>
    NOTE_REQUIRED_ACTIONS.has(action as SupportActionName),
  );
  const canRevise =
    detail?.view === "requester" && detail.allowed_actions.includes("revise");
  const timeZoneNote = formatTimeZoneNote();

  return (
    <div>
      <div className="page-header">
        <div>
          <div style={{ marginBottom: 6 }}>
            <Link href={backHref} className="muted back-link">
              {backLabel}
            </Link>
          </div>
          <h1>{detail ? `Ticket #${shortId(detail.ticket_id)}` : "Ticket Details"}</h1>
        </div>
        {!redirectingApproval && (
          <div className="action-group">
            {canRevise && !revising && (
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => {
                  if (detail) syncRevisionForm(detail);
                  setRevising(true);
                  setBanner(null);
                }}
                disabled={loading}
              >
                Revise request
              </button>
            )}
            <button
              type="button"
              className="btn"
              onClick={() => void loadDetail({ clearBanner: true })}
              disabled={loading}
            >
              Refresh
            </button>
          </div>
        )}
      </div>

      {banner && (
        <div className={`notice notice-${banner.tone}`} role="status" aria-live="polite">
          <span>{banner.text}</span>
          {loadFailed && (
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => void loadDetail({ clearBanner: true })}
              disabled={loading}
            >
              Retry loading
            </button>
          )}
        </div>
      )}

      {loading || redirectingApproval ? (
        <div className="card">
          <div className="empty-state" role="status" aria-live="polite">
            {redirectingApproval ? "Opening approval review..." : "Loading ticket..."}
          </div>
        </div>
      ) : !detail ? (
        <div className="card">
          <div className="empty-state">
            Ticket not found or not accessible in this workspace view.
          </div>
        </div>
      ) : (
        <div className="detail-grid">
          <div className="stack">
            {/* Ticket Summary */}
            <section className="card" aria-label="Ticket summary">
              <div className="card-header">
                <h2>{formatCategory(detail.category)}</h2>
                <div className="action-group">
                  <StatusBadge label={detail.status} tone={statusTone(detail.status)} dot />
                  <StatusBadge
                    label={formatPriority(detail.priority)}
                    tone={priorityTone(detail.priority)}
                  />
                </div>
              </div>
              <div className="card-body">
                <dl className="kv-list">
                  <dt>Ticket ID</dt>
                  <dd className="mono">{detail.ticket_id}</dd>
                  <dt>Request revision</dt>
                  <dd>Revision {detail.revision}</dd>
                  {detail.item_name && (
                    <>
                      <dt>Equipment item</dt>
                      <dd>{detail.item_name}</dd>
                    </>
                  )}
                  {detail.quantity !== null && (
                    <>
                      <dt>Quantity</dt>
                      <dd>{detail.quantity}</dd>
                    </>
                  )}
                  {detail.app_name && (
                    <>
                      <dt>Application</dt>
                      <dd>{detail.app_name}</dd>
                    </>
                  )}
                  {detail.level && (
                    <>
                      <dt>Access level</dt>
                      <dd>{formatAccessLevel(detail.level)}</dd>
                    </>
                  )}
                  {detail.product && (
                    <>
                      <dt>Software product</dt>
                      <dd>{detail.product}</dd>
                    </>
                  )}
                  {detail.symptoms && (
                    <>
                      <dt>Reported symptoms</dt>
                      <dd>{detail.symptoms}</dd>
                    </>
                  )}
                  {detail.environment && (
                    <>
                      <dt>Environment</dt>
                      <dd>{detail.environment}</dd>
                    </>
                  )}
                  {detail.justification && (
                    <>
                      <dt>Business justification</dt>
                      <dd>{detail.justification}</dd>
                    </>
                  )}
                  <dt>Priority</dt>
                  <dd>
                    <StatusBadge
                      label={formatPriority(detail.priority)}
                      tone={priorityTone(detail.priority)}
                    />
                    <div className="field-hint">{formatPriorityDescription(detail.priority)}</div>
                  </dd>
                  <dt>Last updated</dt>
                  <dd className="mono">
                    {formatLocalTimestamp(detail.updated_at, { includeTimeZone: false })}
                  </dd>
                </dl>

                {detail.view === "requester" &&
                  !canRevise &&
                  detail.category !== "software" &&
                  !isTerminalTicketStatus(detail.status) && (
                    <p className="sla-footnote">
                      Request details are locked from revision once fulfillment has started.
                    </p>
                  )}

                <ServiceTargetsPanel
                  responseDueAt={detail.response_due_at}
                  dispositionDueAt={detail.disposition_due_at}
                  status={detail.status}
                />
              </div>
              <div className="table-footnote">{timeZoneNote}</div>
            </section>

            {/* Requester Revision Form (T16) */}
            {canRevise && revising && (
              <section className="card" aria-label="Revise request">
                <div className="card-header">
                  <h2>Revise Request (Creates Revision {detail.revision + 1})</h2>
                </div>
                <div className="card-body">
                  <form onSubmit={handleSubmitRevision}>
                    {detail.category === "equipment" && (
                      <div className="field">
                        <label htmlFor="revise-quantity-input">Quantity (1–5)</label>
                        <input
                          id="revise-quantity-input"
                          type="number"
                          min={1}
                          max={5}
                          className="input"
                          value={revQuantity}
                          onChange={(e) => setRevQuantity(e.target.value)}
                          disabled={submittingRevision}
                          required
                        />
                      </div>
                    )}
                    {detail.category === "access" && (
                      <div className="field">
                        <label htmlFor="revise-level-select">Access level</label>
                        <select
                          id="revise-level-select"
                          className="input"
                          value={revLevel}
                          onChange={(e) => setRevLevel(e.target.value as AccessLevel)}
                          disabled={submittingRevision}
                        >
                          <option value="read_only">Read-only</option>
                          <option value="edit">Edit</option>
                        </select>
                      </div>
                    )}
                    <div className="field">
                      <label htmlFor="revise-justification-input">Business justification</label>
                      <textarea
                        id="revise-justification-input"
                        className="textarea"
                        value={revJustification}
                        onChange={(e) => setRevJustification(e.target.value)}
                        disabled={submittingRevision}
                        maxLength={2000}
                        required
                      />
                    </div>
                    <div className="action-row">
                      <button
                        type="button"
                        className="btn"
                        onClick={() => setRevising(false)}
                        disabled={submittingRevision}
                      >
                        Cancel
                      </button>
                      <button
                        type="submit"
                        className="btn btn-primary"
                        disabled={submittingRevision}
                      >
                        {submittingRevision ? "Saving revision..." : "Submit revision"}
                      </button>
                    </div>
                  </form>
                </div>
              </section>
            )}

            {/* Software Troubleshooting Context */}
            {detail.category === "software" &&
              (detail.attempted_steps.length > 0 || detail.source_ids.length > 0) && (
                <section className="card" aria-label="Troubleshooting evidence">
                  <div className="card-header">
                    <h2>Troubleshooting Context</h2>
                  </div>
                  <div className="card-body">
                    <div className="stack">
                      {detail.attempted_steps.length > 0 && (
                        <div>
                          <div className="section-label">Attempted steps</div>
                          <ol className="steps-list">
                            {detail.attempted_steps.map((step, idx) => (
                              <li key={`${idx}-${step}`}>{step}</li>
                            ))}
                          </ol>
                        </div>
                      )}
                      {detail.source_ids.length > 0 && (
                        <div>
                          <div className="section-label">Cited knowledge sources</div>
                          <div className="citation-chips">
                            {detail.source_ids.map((cid, idx) => {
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
                        </div>
                      )}
                    </div>
                  </div>
                </section>
              )}

            {/* Chronological Timeline */}
            <section className="card" aria-label="Ticket timeline">
              <div className="card-header">
                <h2>Status Timeline</h2>
                <span className="muted" style={{ fontSize: 12 }}>
                  {detail.timeline.length} {detail.timeline.length === 1 ? "event" : "events"}
                </span>
              </div>
              <div className="card-body">
                {detail.timeline.length === 0 ? (
                  <p className="muted" style={{ margin: 0 }}>
                    No timeline entries recorded.
                  </p>
                ) : (
                  <ol className="timeline">
                    {detail.timeline.map((entry, idx) => {
                      const transition = formatStatusTransition(
                        entry.from_status,
                        entry.to_status,
                      );
                      return (
                        <li
                          key={`${entry.occurred_at}-${entry.action}-${idx}`}
                          className="timeline-item"
                        >
                          <div className="timeline-head">
                            <strong>{formatTimelineAction(entry.action, detail.category)}</strong>
                            <span className="mono muted">
                              Revision {entry.revision} ·{" "}
                              {formatLocalTimestamp(entry.occurred_at, { includeTimeZone: false })}
                            </span>
                          </div>
                          {transition && <div className="timeline-transition">{transition}</div>}
                          {entry.public_note && (
                            <div className="timeline-note">{entry.public_note}</div>
                          )}
                        </li>
                      );
                    })}
                  </ol>
                )}
              </div>
              {detail.timeline.length > 0 && (
                <div className="table-footnote">{timeZoneNote}</div>
              )}
            </section>
          </div>

          <aside className="stack">
            {/* Persisted Allocated Assets */}
            {detail.category === "equipment" && (
              <section className="card" aria-label="Allocated equipment">
                <div className="card-header">
                  <h2>Allocated Equipment</h2>
                </div>
                <div className="card-body">
                  {detail.allocated_asset_tags.length > 0 ? (
                    <ul className="asset-list">
                      {detail.allocated_asset_tags.map((tag) => (
                        <li key={tag} className="asset-tag">
                          {tag}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="muted" style={{ margin: 0 }}>
                      No assets allocated yet.
                    </p>
                  )}
                </div>
              </section>
            )}

            {/* Support Actions */}
            {detail.view === "support" && (
              <section className="card" aria-label="Support actions">
                <div className="card-header">
                  <h2>Support Actions</h2>
                </div>
                <div className="card-body">
                  {supportAllowed.length > 0 ? (
                    <div className="stack" style={{ gap: 12 }}>
                      {showSupportNoteBox && (
                        <div className="field" style={{ marginBottom: 0 }}>
                          <label htmlFor="support-action-note">
                            Support note{" "}
                            <span className="muted">
                              (required for work notes, resolution, or failure closure)
                            </span>
                          </label>
                          <textarea
                            id="support-action-note"
                            className="textarea"
                            value={supportNote}
                            onChange={(e) => setSupportNote(e.target.value)}
                            placeholder="Document diagnostic findings, resolution summary, or follow-up reason..."
                            disabled={acting !== null || loading}
                            maxLength={2000}
                          />
                        </div>
                      )}

                      {supportAllowed.includes("start") && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => void handleSupportAction("start")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "start"
                            ? "Starting..."
                            : formatTicketAction("start", detail.category)}
                        </button>
                      )}
                      {supportAllowed.includes("complete") && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => void handleSupportAction("complete")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "complete"
                            ? "Allocating equipment..."
                            : formatTicketAction("complete", detail.category)}
                        </button>
                      )}
                      {supportAllowed.includes("record_work") && (
                        <button
                          type="button"
                          className="btn"
                          onClick={() => void handleSupportAction("record_work")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "record_work"
                            ? "Saving note..."
                            : formatTicketAction("record_work", detail.category)}
                        </button>
                      )}
                      {supportAllowed.includes("resolve") && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => void handleSupportAction("resolve")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "resolve"
                            ? "Marking resolved..."
                            : formatTicketAction("resolve", detail.category)}
                        </button>
                      )}
                      {supportAllowed.includes("reconcile") && (
                        <button
                          type="button"
                          className="btn"
                          onClick={() => void handleSupportAction("reconcile")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "reconcile"
                            ? "Verifying..."
                            : formatTicketAction("reconcile", detail.category)}
                        </button>
                      )}
                      {supportAllowed.includes("retry") && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => void handleSupportAction("retry")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "retry"
                            ? "Retrying..."
                            : formatTicketAction("retry", detail.category)}
                        </button>
                      )}
                      {supportAllowed.includes("close_failed") && (
                        <button
                          type="button"
                          className="btn btn-danger"
                          onClick={() => void handleSupportAction("close_failed")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "close_failed"
                            ? "Closing..."
                            : formatTicketAction("close_failed", detail.category)}
                        </button>
                      )}
                    </div>
                  ) : (
                    <p className="muted" style={{ margin: 0 }}>
                      {isTerminalTicketStatus(detail.status)
                        ? `This ticket is closed (${detail.status}). No further support actions are available.`
                        : `No support actions are available while status is ${detail.status}.`}
                    </p>
                  )}
                </div>
              </section>
            )}

            <CitationInspector
              chunkId={selectedCitationId}
              onClose={() => setSelectedCitationId(null)}
            />
          </aside>
        </div>
      )}
    </div>
  );
}
