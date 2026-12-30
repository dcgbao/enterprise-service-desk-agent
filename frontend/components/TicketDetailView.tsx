"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  ApiError,
  api,
  describeApiError,
  generateIdempotencyKey,
  isApprovalDetail,
} from "../lib/api";
import {
  formatCategory,
  formatTimelineAction,
  formatUtcTimestamp,
  priorityTone,
  shortId,
  statusTone,
} from "../lib/format";
import type { SupportActionName, TicketDetail, TicketViewScope } from "../lib/types";
import { useAuth } from "./AuthProvider";
import { StatusBadge } from "./StatusBadge";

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
  const [banner, setBanner] = useState<{
    tone: "info" | "success" | "warning" | "danger";
    text: string;
  } | null>(null);

  const actionKeysRef = useRef<Map<string, string>>(new Map());
  const requestIdRef = useRef(0);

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
    [ticketId, viewScope, handleUnauthorized, router],
  );

  useEffect(() => {
    if (user) {
      void loadDetail({ clearBanner: true });
    }
  }, [user, loadDetail]);

  async function handleSupportAction(action: SupportActionName) {
    if (!user || !detail || acting || loading) return;
    setActing(action);
    setBanner(null);

    const keyScope = `${detail.ticket_id}:${action}:${detail.revision}:${detail.ticket_version}`;
    let idempotencyKey = actionKeysRef.current.get(keyScope);
    if (!idempotencyKey) {
      idempotencyKey = generateIdempotencyKey();
      actionKeysRef.current.set(keyScope, idempotencyKey);
    }

    try {
      const result = await api.performSupportAction(
        detail.ticket_id,
        {
          action,
          revision: detail.revision,
          ticket_version: detail.ticket_version,
        },
        user.csrf_token,
        idempotencyKey,
      );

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
          setBanner({ tone: "info", text: "Equipment fulfillment started." });
        } else if (result.result_code === "fulfilled") {
          setBanner({
            tone: "success",
            text: "Equipment allocated and ticket marked Fulfilled.",
          });
        } else if (result.result_code === "needs_attention") {
          setBanner({
            tone: "warning",
            text: "Fulfillment could not be completed (for example, insufficient inventory or failed revalidation). Ticket moved to Needs attention.",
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
            text: "Ticket state or version changed before your action completed. The latest state has been loaded.",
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

  const effectiveView = detail?.view ?? (viewScope === "support" ? "support" : "requester");
  const backHref = effectiveView === "support" ? "/support" : "/requests?tab=tickets";
  const backLabel =
    effectiveView === "support" ? "← Back to Support Queue" : "← Back to My Tickets";

  return (
    <div>
      <div className="page-header">
        <div>
          <div style={{ marginBottom: 6 }}>
            <Link href={backHref} className="muted">
              {backLabel}
            </Link>
          </div>
          <h1>{detail ? `Ticket #${shortId(detail.ticket_id)}` : "Ticket Details"}</h1>
        </div>
        {!redirectingApproval && (
          <button
            type="button"
            className="btn"
            onClick={() => void loadDetail({ clearBanner: true })}
            disabled={loading}
          >
            Refresh
          </button>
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
                  <StatusBadge label={detail.status} tone={statusTone(detail.status)} />
                  <StatusBadge label={detail.priority} tone={priorityTone(detail.priority)} />
                </div>
              </div>
              <div className="card-body">
                <dl className="kv-list">
                  <dt>Ticket ID</dt>
                  <dd className="mono">{detail.ticket_id}</dd>
                  <dt>Revision / Version</dt>
                  <dd className="mono">
                    Rev {detail.revision} · v{detail.ticket_version}
                  </dd>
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
                      <dd>{detail.level}</dd>
                    </>
                  )}
                  {detail.justification && (
                    <>
                      <dt>Business justification</dt>
                      <dd>{detail.justification}</dd>
                    </>
                  )}
                  <dt>Response SLA target</dt>
                  <dd className="mono">{formatUtcTimestamp(detail.response_due_at)}</dd>
                  <dt>Disposition SLA target</dt>
                  <dd className="mono">{formatUtcTimestamp(detail.disposition_due_at)}</dd>
                  <dt>Last updated</dt>
                  <dd className="mono">{formatUtcTimestamp(detail.updated_at)}</dd>
                </dl>
              </div>
            </section>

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
                    {detail.timeline.map((entry, idx) => (
                      <li
                        key={`${entry.occurred_at}-${entry.action}-${idx}`}
                        className="timeline-item"
                      >
                        <div className="timeline-head">
                          <strong>{formatTimelineAction(entry.action)}</strong>
                          <span className="mono muted">
                            Rev {entry.revision} · {formatUtcTimestamp(entry.occurred_at)}
                          </span>
                        </div>
                        {(entry.from_status || entry.to_status) && (
                          <div className="muted" style={{ fontSize: 12, marginBottom: 4 }}>
                            {entry.from_status ? `${entry.from_status} → ` : ""}
                            {entry.to_status ?? ""}
                          </div>
                        )}
                        {entry.public_note && <div>{entry.public_note}</div>}
                      </li>
                    ))}
                  </ol>
                )}
              </div>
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

            {/* Support Fulfillment Actions */}
            {detail.view === "support" && (
              <section className="card" aria-label="Support fulfillment actions">
                <div className="card-header">
                  <h2>Fulfillment Actions</h2>
                </div>
                <div className="card-body">
                  {detail.allowed_actions.length > 0 ? (
                    <div className="stack" style={{ gap: 10 }}>
                      {detail.allowed_actions.includes("start") && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => void handleSupportAction("start")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "start" ? "Starting..." : "Start fulfillment"}
                        </button>
                      )}
                      {detail.allowed_actions.includes("complete") && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => void handleSupportAction("complete")}
                          disabled={acting !== null || loading}
                        >
                          {acting === "complete"
                            ? "Allocating equipment..."
                            : "Complete fulfillment"}
                        </button>
                      )}
                    </div>
                  ) : (
                    <p className="muted" style={{ margin: 0 }}>
                      No fulfillment actions are available in status {detail.status}.
                    </p>
                  )}
                </div>
              </section>
            )}
          </aside>
        </div>
      )}
    </div>
  );
}
