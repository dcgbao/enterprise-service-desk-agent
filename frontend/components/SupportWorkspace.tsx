"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { ApiError, api, describeApiError } from "../lib/api";
import {
  FINAL_DISPOSITION_HELP,
  FINAL_DISPOSITION_LABEL,
  formatCategory,
  formatLocalTimestamp,
  formatPriority,
  formatTicketAction,
  formatTimeZoneNote,
  isTerminalTicketStatus,
  priorityTone,
  shortId,
  statusTone,
} from "../lib/format";
import type { TicketSummary } from "../lib/types";
import { useAuth } from "./AuthProvider";
import { StatusBadge } from "./StatusBadge";

type QueueFilter = "all" | "actionable" | "needs_attention" | "closed";

export function SupportWorkspace() {
  const { user, handleUnauthorized } = useAuth();
  const [tickets, setTickets] = useState<TicketSummary[]>([]);
  const [filter, setFilter] = useState<QueueFilter>("all");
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

  const filteredTickets = tickets.filter((ticket) => {
    if (filter === "actionable") return ticket.allowed_actions.length > 0;
    if (filter === "needs_attention") return ticket.status === "Needs attention";
    if (filter === "closed") return isTerminalTicketStatus(ticket.status);
    return true;
  });
  const timeZoneNote = formatTimeZoneNote();

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>IT Support Queue</h1>
          <p className="page-subtitle">
            Assigned software escalations, equipment fulfillments, and recovery follow-up.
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
        <div className="card-header">
          <div className="action-group">
            <h2>Assigned Tickets</h2>
            <div className="filter-pills" role="group" aria-label="Filter support queue">
              {(
                [
                  ["all", "All"],
                  ["actionable", "Actionable"],
                  ["needs_attention", "Needs attention"],
                  ["closed", "Closed"],
                ] as const
              ).map(([value, label]) => (
                <button
                  key={value}
                  type="button"
                  className={`filter-pill${filter === value ? " filter-pill-active" : ""}`}
                  onClick={() => setFilter(value)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
          <span className="muted" style={{ fontSize: 12 }}>
            {filteredTickets.length} {filteredTickets.length === 1 ? "ticket" : "tickets"}
          </span>
        </div>

        {loading ? (
          <div className="empty-state">Loading assigned work...</div>
        ) : filteredTickets.length === 0 ? (
          <div className="empty-state">
            <div className="empty-state-box">
              <p className="empty-state-title">
                {tickets.length === 0 ? "No assigned tickets" : "No matching tickets"}
              </p>
              <p className="empty-state-desc">
                {tickets.length === 0
                  ? "Software escalations, approved equipment requests, and recovery items assigned to you will appear here."
                  : "Adjust the queue filter to view your other assigned tickets."}
              </p>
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
                  <th>Available actions</th>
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
                        <StatusBadge label={ticket.status} tone={statusTone(ticket.status)} dot />
                      </td>
                      <td>
                        <StatusBadge
                          label={formatPriority(ticket.priority)}
                          tone={priorityTone(ticket.priority)}
                        />
                      </td>
                      <td>
                        {ticket.allowed_actions.length > 0 ? (
                          <div className="action-group">
                            {ticket.allowed_actions.map((action) => (
                              <StatusBadge
                                key={action}
                                label={formatTicketAction(action, ticket.category)}
                                tone={action === "close_failed" ? "warning" : "info"}
                              />
                            ))}
                          </div>
                        ) : (
                          <span className="muted">{closed ? "None" : "Waiting"}</span>
                        )}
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
                          href={`/tickets/${ticket.ticket_id}?view=support`}
                          className="btn btn-primary btn-sm"
                        >
                          Open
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
    </div>
  );
}
