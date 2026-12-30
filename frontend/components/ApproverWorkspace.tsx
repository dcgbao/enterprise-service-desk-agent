"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { ApiError, api, describeApiError } from "../lib/api";
import {
  formatCategory,
  formatUtcTimestamp,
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
        {loading ? (
          <div className="empty-state">Loading pending approvals...</div>
        ) : approvals.length === 0 ? (
          <div className="empty-state">No pending approvals are currently assigned to you.</div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Ticket</th>
                  <th>Requester</th>
                  <th>Category</th>
                  <th>Request Summary</th>
                  <th>Revision</th>
                  <th>Priority</th>
                  <th>Status</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {approvals.map((item) => (
                  <tr key={item.approval_id}>
                    <td className="mono">#{shortId(item.ticket_id)}</td>
                    <td>{item.requester_display_name}</td>
                    <td>{formatCategory(item.category)}</td>
                    <td>
                      {item.category === "equipment"
                        ? `${item.quantity ?? "—"} × ${item.item_name ?? "Equipment"}`
                        : `${item.app_name ?? "Application"} (${item.level ?? "—"})`}
                    </td>
                    <td className="mono">
                      Rev {item.revision} (v{item.ticket_version})
                    </td>
                    <td>
                      <StatusBadge label={item.priority} tone={priorityTone(item.priority)} />
                    </td>
                    <td>
                      <StatusBadge
                        label={item.ticket_status}
                        tone={statusTone(item.ticket_status)}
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
          </div>
        )}
      </section>
    </div>
  );
}
