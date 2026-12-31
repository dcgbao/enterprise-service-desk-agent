"use client";

import {
  FINAL_DISPOSITION_HELP,
  FINAL_DISPOSITION_LABEL,
  FIRST_RESPONSE_HELP,
  FIRST_RESPONSE_LABEL,
  SLA_SECTION_LABEL,
  formatLocalTimestamp,
  isTerminalTicketStatus,
} from "../lib/format";

interface ServiceTargetsPanelProps {
  responseDueAt: string;
  dispositionDueAt: string;
  status: string;
  includeTimeZone?: boolean;
}

export function ServiceTargetsPanel({
  responseDueAt,
  dispositionDueAt,
  status,
  includeTimeZone = false,
}: ServiceTargetsPanelProps) {
  const closed = isTerminalTicketStatus(status);
  return (
    <div className="sla-block" aria-label={SLA_SECTION_LABEL}>
      <div className="section-label">{SLA_SECTION_LABEL}</div>
      <div className="sla-strip">
        <div title={FIRST_RESPONSE_HELP}>
          <div className="sla-cell-label info-hint">{FIRST_RESPONSE_LABEL}</div>
          <div className="sla-cell-value mono">
            {formatLocalTimestamp(responseDueAt, { includeTimeZone })}
          </div>
          <div className="sla-cell-help">Initial service desk response from creation</div>
        </div>
        <div title={FINAL_DISPOSITION_HELP}>
          <div className="sla-cell-label info-hint">{FINAL_DISPOSITION_LABEL}</div>
          <div className="sla-cell-value mono">
            {formatLocalTimestamp(dispositionDueAt, { includeTimeZone })}
          </div>
          <div className="sla-cell-help">
            Final outcome (fulfilled, resolved, rejected, or closed)
          </div>
        </div>
      </div>
      {closed && (
        <p className="sla-footnote">
          Ticket closed ({status}) — historical service targets shown for reference.
        </p>
      )}
    </div>
  );
}
