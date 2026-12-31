"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { ApiError, api, describeApiError } from "../lib/api";
import {
  FINAL_DISPOSITION_HELP,
  FINAL_DISPOSITION_LABEL,
  formatAccessLevel,
  formatCategory,
  formatLocalTimestamp,
  formatPriority,
  formatTimeZoneNote,
  priorityTone,
  shortId,
  statusTone,
} from "../lib/format";
import type { ApprovalDetail } from "../lib/types";
import { useAuth } from "./AuthProvider";
import { StatusBadge } from "./StatusBadge";

export function ApproverWorkspace() {
  const { user, handleUnauthorized } = useAuth();
  const [approvals, setApprovals] = useState<ApprovalDetail[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadQueue = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await api.listApprovals();
      setApprovals(data);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        handleUnauthorized();
        return;
      }
      setError(describeApiError(err, "Unable to load assigned approvals."));
    } finally {
      setLoading(false);
    }
  }, [handleUnauthorized]);

  useEffect(() => {
    if (user) {
      void loadQueue();
    }
  }, [user, loadQueue]);

  const timeZoneNote = formatTimeZoneNote();

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Approver Queue</h1>
          <p className="page-subtitle">
            Pending request revisions assigned under your current organizational authority.
          </p>
        </div>
        <button
          type="button"
          className="btn"
          onClick={() => void loadQueue()}
          disabled={loading}
        >
          Refresh
        </button>
      </div>

      {error && (
        <div className="notice notice-danger" role="alert">
          {error}
        </div>
      )}

      <section className="card" aria-label="Pending approvals">
        <div className="card-header">
          <h2>Pending Revisions</h2>
          <span className="muted" style={{ fontSize: 12 }}>
            {approvals.length} pending
          </span>
        </div>
        {loading ? (
          <div className="empty-state">Loading pending approvals...</div>
        ) : approvals.length === 0 ? (
          <div className="empty-state">
            <div className="empty-state-box">
              <p className="empty-state-title">No pending approvals</p>
              <p className="empty-state-desc">
                All equipment and application access requests under your authority are up to date.
              </p>
            </div>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Ticket</th>
                  <th>Requester</th>
                  <th>Category</th>
                  <th>Request summary</th>
                  <th>Priority</th>
                  <th title={FINAL_DISPOSITION_HELP}>{FINAL_DISPOSITION_LABEL}</th>
                  <th>Status</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {approvals.map((item) => (
                  <tr key={item.approval_id}>
                    <td className="mono">#{shortId(item.ticket_id)}</td>
                    <td>{item.requester_display_name}</td>
                    <td>
                      <span className="category-tag">{formatCategory(item.category)}</span>
                    </td>
                    <td>
                      {item.category === "equipment"
                        ? `${item.quantity ?? "—"} × ${item.item_name ?? "Equipment"}`
                        : `${item.app_name ?? "Application"} (${formatAccessLevel(item.level)})`}
                    </td>
                    <td>
                      <StatusBadge
                        label={formatPriority(item.priority)}
                        tone={priorityTone(item.priority)}
                      />
                    </td>
                    <td className="mono" title={FINAL_DISPOSITION_HELP}>
                      {formatLocalTimestamp(item.disposition_due_at, { includeTimeZone: false })}
                    </td>
                    <td>
                      <StatusBadge
                        label={item.ticket_status}
                        tone={statusTone(item.ticket_status)}
                        dot
                      />
                    </td>
                    <td>
                      <Link
                        href={`/approvals/${item.approval_id}`}
                        className="btn btn-primary btn-sm"
                      >
                        Review
                      </Link>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="table-footnote">{timeZoneNote}</div>
          </div>
        )}
      </section>
    </div>
  );
}
