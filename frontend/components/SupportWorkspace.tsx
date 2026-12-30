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
import type { TicketSummary } from "../lib/types";
import { useAuth } from "./AuthProvider";
import { StatusBadge } from "./StatusBadge";

export function SupportWorkspace() {
  const { user, handleUnauthorized } = useAuth();
  const [tickets, setTickets] = useState<TicketSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadAssigned = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await api.listTickets("support");
      setTickets(data);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        handleUnauthorized();
        return;
      }
      setError(describeApiError(err, "Unable to load assigned support work."));
    } finally {
      setLoading(false);
    }
  }, [handleUnauthorized]);

  useEffect(() => {
    if (user) {
      void loadAssigned();
    }
  }, [user, loadAssigned]);

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Support Queue</h1>
          <p className="page-subtitle">
            Tickets currently assigned to you for fulfillment or follow-up.
          </p>
        </div>
        <button
          type="button"
          className="btn"
          onClick={() => void loadAssigned()}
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

      <section className="card" aria-label="Assigned tickets">
        {loading ? (
          <div className="empty-state">Loading assigned work...</div>
        ) : tickets.length === 0 ? (
          <div className="empty-state">No tickets are currently assigned to you.</div>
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
                  <th>Available Actions</th>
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
                      <StatusBadge label={ticket.priority} tone={priorityTone(ticket.priority)} />
                    </td>
                    <td className="mono">
                      Rev {ticket.revision} (v{ticket.ticket_version})
                    </td>
                    <td>
                      {ticket.allowed_actions.length > 0 ? (
                        <div className="action-group">
                          {ticket.allowed_actions.map((action) => (
                            <StatusBadge
                              key={action}
                              label={action === "start" ? "Start fulfillment" : "Complete fulfillment"}
                              tone="info"
                            />
                          ))}
                        </div>
                      ) : (
                        <span className="muted">None</span>
                      )}
                    </td>
                    <td className="mono">{formatUtcTimestamp(ticket.updated_at)}</td>
                    <td>
                      <Link
                        href={`/tickets/${ticket.ticket_id}?view=support`}
                        className="btn btn-primary btn-sm"
                      >
                        Open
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
