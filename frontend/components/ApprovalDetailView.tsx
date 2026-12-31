"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, api, describeApiError, generateIdempotencyKey } from "../lib/api";
import {
  formatAccessLevel,
  formatCategory,
  formatDecision,
  formatLocalTimestamp,
  formatPriority,
  formatPriorityDescription,
  formatTimeZoneNote,
  priorityTone,
  shortId,
  statusTone,
} from "../lib/format";
import type { ApprovalAction, ApprovalDetail } from "../lib/types";
import { useAuth } from "./AuthProvider";
import { ServiceTargetsPanel } from "./ServiceTargetsPanel";
import { StatusBadge } from "./StatusBadge";

export function ApprovalDetailView({ approvalId }: { approvalId: string }) {
  const { user, handleUnauthorized } = useAuth();
  const [detail, setDetail] = useState<ApprovalDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [submitting, setSubmitting] = useState<ApprovalAction | null>(null);
  const [reason, setReason] = useState("");
  const [banner, setBanner] = useState<{
    tone: "info" | "success" | "warning" | "danger";
    text: string;
  } | null>(null);

  const decisionKeysRef = useRef<Map<string, string>>(new Map());
  const requestIdRef = useRef(0);

  const loadDetail = useCallback(
    async ({ clearBanner = false } = {}): Promise<boolean> => {
      const requestId = ++requestIdRef.current;
      setLoading(true);
      setLoadFailed(false);
      if (clearBanner) {
        setBanner(null);
      }
      try {
        const data = await api.getApproval(approvalId);
        if (requestIdRef.current !== requestId) return false;
        setDetail(data);
        return true;
      } catch (err) {
        if (requestIdRef.current !== requestId) return false;
        if (err instanceof ApiError && err.status === 401) {
          handleUnauthorized();
          return false;
        }
        // Clear stale approval data so obsolete actions cannot be submitted after a failed refresh.
        setDetail(null);
        setLoadFailed(true);
        setBanner({
          tone: "danger",
          text: describeApiError(err, "Unable to load this approval."),
        });
        return false;
      } finally {
        if (requestIdRef.current === requestId) {
          setLoading(false);
        }
      }
    },
    [approvalId, handleUnauthorized],
  );

  useEffect(() => {
    if (user) {
      void loadDetail({ clearBanner: true });
    }
  }, [user, loadDetail]);

  async function handleDecision(decision: ApprovalAction) {
    if (!user || !detail || submitting || loading) return;
    const trimmedReason = reason.trim();
    if (decision === "reject" && !trimmedReason) {
      setBanner({ tone: "danger", text: "Provide a reason before rejecting this request." });
      return;
    }

    setSubmitting(decision);
    setBanner(null);

    const keyScope = `${detail.approval_id}:${detail.revision}:${detail.ticket_version}:${decision}:${trimmedReason}`;
    let idempotencyKey = decisionKeysRef.current.get(keyScope);
    if (!idempotencyKey) {
      idempotencyKey = generateIdempotencyKey();
      decisionKeysRef.current.set(keyScope, idempotencyKey);
    }

    try {
      const result = await api.decideApproval(
        detail.approval_id,
        {
          decision,
          revision: detail.revision,
          ticket_version: detail.ticket_version,
          reason: trimmedReason || null,
        },
        user.csrf_token,
        idempotencyKey,
      );
      setReason("");
      const refreshed = await loadDetail();
      if (refreshed) {
        setBanner({
          tone: result.result_code === "approved" ? "success" : "info",
          text:
            result.result_code === "approved"
              ? "Request approved and handed off for fulfillment."
              : "Request rejected and closed with your reason.",
        });
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        handleUnauthorized();
        return;
      }
      if (err instanceof ApiError && err.status === 409) {
        // Only claim the latest revision loaded if the refresh actually succeeded.
        const refreshed = await loadDetail();
        if (refreshed) {
          setBanner({
            tone: "warning",
            text: "This request changed before your decision was recorded. The latest revision details have been loaded.",
          });
        }
      } else {
        setBanner({
          tone: "danger",
          text: describeApiError(err, "Unable to record decision."),
        });
      }
    } finally {
      setSubmitting(null);
    }
  }

  const canApprove = !loading && !loadFailed && (detail?.allowed_actions.includes("approve") ?? false);
  const canReject = !loading && !loadFailed && (detail?.allowed_actions.includes("reject") ?? false);
  const timeZoneNote = formatTimeZoneNote();

  return (
    <div>
      <div className="page-header">
        <div>
          <div style={{ marginBottom: 6 }}>
            <Link href="/approvals" className="muted">
              ← Back to Approvals
            </Link>
          </div>
          <h1>
            {detail ? `Approval Review · Ticket #${shortId(detail.ticket_id)}` : "Approval Review"}
          </h1>
        </div>
        <button
          type="button"
          className="btn"
          onClick={() => void loadDetail({ clearBanner: true })}
          disabled={loading}
        >
          Refresh
        </button>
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

      {loading ? (
        <div className="card">
          <div className="empty-state">Loading approval details...</div>
        </div>
      ) : !detail ? (
        <div className="card">
          <div className="empty-state">
            <div className="stack" style={{ alignItems: "center" }}>
              <span>
                {loadFailed
                  ? "Unable to load the latest approval details."
                  : "Approval not found or outside your current approval authority."}
              </span>
              {loadFailed && (
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={() => void loadDetail({ clearBanner: true })}
                >
                  Retry loading
                </button>
              )}
            </div>
          </div>
        </div>
      ) : (
        <div className="detail-grid">
          <section className="card" aria-label="Revision details">
            <div className="card-header">
              <h2>Request Revision {detail.revision}</h2>
              <div className="action-group">
                <StatusBadge
                  label={detail.ticket_status}
                  tone={statusTone(detail.ticket_status)}
                  dot
                />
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
                <dt>Approval ID</dt>
                <dd className="mono">{detail.approval_id}</dd>
                <dt>Requester</dt>
                <dd>{detail.requester_display_name}</dd>
                <dt>Category</dt>
                <dd>{formatCategory(detail.category)}</dd>
                {detail.category === "equipment" ? (
                  <>
                    <dt>Equipment item</dt>
                    <dd>{detail.item_name ?? "—"}</dd>
                    <dt>Quantity</dt>
                    <dd>{detail.quantity ?? "—"}</dd>
                  </>
                ) : (
                  <>
                    <dt>Application</dt>
                    <dd>{detail.app_name ?? "—"}</dd>
                    <dt>Access level</dt>
                    <dd>{formatAccessLevel(detail.level)}</dd>
                  </>
                )}
                <dt>Business justification</dt>
                <dd>{detail.justification}</dd>
                <dt>Request revision</dt>
                <dd>
                  Revision {detail.revision}
                  {detail.revision !== detail.current_rev
                    ? ` (superseded by Revision ${detail.current_rev})`
                    : ""}
                </dd>
                <dt>Priority</dt>
                <dd>
                  <StatusBadge
                    label={formatPriority(detail.priority)}
                    tone={priorityTone(detail.priority)}
                  />
                  <div className="field-hint">{formatPriorityDescription(detail.priority)}</div>
                </dd>
                <dt>Decision status</dt>
                <dd>
                  <StatusBadge
                    label={formatDecision(detail.decision)}
                    tone={statusTone(detail.decision)}
                    dot
                  />
                </dd>
                {detail.decision_reason && (
                  <>
                    <dt>Decision note</dt>
                    <dd>{detail.decision_reason}</dd>
                  </>
                )}
                {detail.decided_at && (
                  <>
                    <dt>Decided at</dt>
                    <dd className="mono">
                      {formatLocalTimestamp(detail.decided_at, { includeTimeZone: false })}
                    </dd>
                  </>
                )}
                {detail.invalidated_at && (
                  <>
                    <dt>Invalidated at</dt>
                    <dd className="mono">
                      {formatLocalTimestamp(detail.invalidated_at, { includeTimeZone: false })}
                    </dd>
                  </>
                )}
              </dl>

              <ServiceTargetsPanel
                responseDueAt={detail.response_due_at}
                dispositionDueAt={detail.disposition_due_at}
                status={detail.ticket_status}
              />
            </div>
            <div className="table-footnote">{timeZoneNote}</div>
          </section>

          <aside className="card" aria-label="Approval decision">
            <div className="card-header">
              <h2>Decision</h2>
            </div>
            <div className="card-body">
              {canApprove || canReject ? (
                <div className="stack">
                  <div className="field" style={{ marginBottom: 0 }}>
                    <label htmlFor="decision-reason-input">
                      Decision note (required for rejection)
                    </label>
                    <textarea
                      id="decision-reason-input"
                      className="textarea"
                      value={reason}
                      onChange={(e) => setReason(e.target.value)}
                      placeholder="Optional note for approval, required explanation for rejection."
                      disabled={submitting !== null}
                      maxLength={2000}
                    />
                  </div>
                  <div className="action-group">
                    {canApprove && (
                      <button
                        type="button"
                        className="btn btn-primary"
                        style={{ flex: 1 }}
                        onClick={() => void handleDecision("approve")}
                        disabled={submitting !== null}
                      >
                        {submitting === "approve" ? "Approving..." : "Approve request"}
                      </button>
                    )}
                    {canReject && (
                      <button
                        type="button"
                        className="btn btn-danger"
                        style={{ flex: 1 }}
                        onClick={() => void handleDecision("reject")}
                        disabled={submitting !== null}
                      >
                        {submitting === "reject" ? "Rejecting..." : "Reject request"}
                      </button>
                    )}
                  </div>
                </div>
              ) : (
                <p className="muted" style={{ margin: 0 }}>
                  {detail.invalidated_at
                    ? "This approval has been superseded or invalidated. No further decision can be recorded."
                    : detail.revision !== detail.current_rev
                      ? "This approval belongs to a prior revision. Review the latest pending approval in your queue."
                      : `Decision recorded (${formatDecision(detail.decision)}). No further action is available on this approval.`}
                </p>
              )}
            </div>
          </aside>
        </div>
      )}
    </div>
  );
}
