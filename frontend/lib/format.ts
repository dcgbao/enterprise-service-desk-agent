import type { Category, ConversationView, DraftPhase, Role, TicketAllowedAction } from "./types";

export const SLA_SECTION_LABEL = "Service targets (SLA)";
export const FIRST_RESPONSE_LABEL = "First response due";
export const FIRST_RESPONSE_HELP =
  "Target time for initial IT Service Desk response, measured from ticket creation.";
export const FINAL_DISPOSITION_LABEL = "Final disposition due";
export const FINAL_DISPOSITION_HELP =
  "Target time for final ticket outcome (fulfilled, resolved, rejected, or closed), measured from ticket creation.";

const TERMINAL_STATUSES = new Set(["Fulfilled", "Resolved", "Rejected", "Failed"]);

export function isTerminalTicketStatus(status: string): boolean {
  return TERMINAL_STATUSES.has(status);
}

export function formatUtcTimestamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return `${date.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

export function resolveBrowserTimeZone(): string | undefined {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone;
  } catch {
    return undefined;
  }
}

export function formatLocalTimestamp(
  iso: string | null | undefined,
  options?: { includeTimeZone?: boolean; timeZone?: string },
): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const includeTimeZone = options?.includeTimeZone ?? true;
  const timeZone = options?.timeZone ?? resolveBrowserTimeZone();
  return new Intl.DateTimeFormat("en-GB", {
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    ...(includeTimeZone ? { timeZoneName: "short" } : {}),
    ...(timeZone ? { timeZone } : {}),
  }).format(date);
}

export function getLocalTimeZoneLabel(options?: { timeZone?: string }): string {
  const timeZone = options?.timeZone ?? resolveBrowserTimeZone();
  if (timeZone) {
    return timeZone;
  }
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZoneName: "short",
  }).formatToParts(new Date());
  return parts.find((part) => part.type === "timeZoneName")?.value ?? "local time";
}

export function formatTimeZoneNote(options?: { timeZone?: string }): string {
  return `All times in ${getLocalTimeZoneLabel(options)}`;
}

export function formatDurationHours(hours: number): string {
  return `${hours} ${hours === 1 ? "hour" : "hours"}`;
}

export function shortId(id: string): string {
  return id.length > 8 ? id.slice(0, 8) : id;
}

export function deriveConversationTitle(
  view: Pick<ConversationView, "conversation_id" | "draft" | "messages">,
): string {
  const draft = view.draft;
  if (draft) {
    if (draft.category === "software" && draft.product) {
      return draft.symptoms
        ? `${draft.product} — ${draft.symptoms}`.slice(0, 56)
        : draft.product;
    }
    if (draft.category === "equipment" && draft.item) {
      return draft.quantity !== null ? `${draft.quantity} × ${draft.item}` : draft.item;
    }
    if (draft.category === "access" && draft.application_name) {
      return draft.level
        ? `${draft.application_name} (${formatAccessLevel(draft.level)})`
        : draft.application_name;
    }
  }
  const firstUserMsg = view.messages.find((m) => m.speaker === "requester" && m.text.trim());
  if (firstUserMsg) {
    const collapsed = firstUserMsg.text.trim().replace(/\s+/g, " ");
    return collapsed.length > 48 ? `${collapsed.slice(0, 47).trimEnd()}…` : collapsed;
  }
  return `Conversation #${shortId(view.conversation_id)}`;
}

export function formatRole(role: Role): string {
  switch (role) {
    case "requester":
      return "Requester";
    case "approver":
      return "Approver";
    case "support":
      return "IT Support";
  }
}

export function formatCategory(category: Category | null | undefined): string {
  switch (category) {
    case "equipment":
      return "Equipment request";
    case "access":
      return "Application access";
    case "software":
      return "Software support";
    default:
      return "Not determined";
  }
}

export function formatAccessLevel(level: string | null | undefined): string {
  switch (level) {
    case "read_only":
      return "Read-only";
    case "edit":
      return "Edit";
    default:
      return level ?? "—";
  }
}

export function formatPhase(phase: DraftPhase): string {
  switch (phase) {
    case "collecting":
      return "In progress";
    case "ready_to_submit":
      return "Ready to submit";
    case "ready_to_escalate":
      return "Ready to escalate";
    case "submitted":
      return "Submitted";
    case "closed":
      return "Closed";
  }
}

export function formatDecision(decision: string): string {
  switch (decision) {
    case "pending":
      return "Pending";
    case "approved":
      return "Approved";
    case "rejected":
      return "Rejected";
    default:
      return decision;
  }
}

export function formatPriority(priority: string): string {
  switch (priority) {
    case "P1":
      return "P1 · Critical";
    case "P2":
      return "P2 · High";
    case "P3":
      return "P3 · Medium";
    case "P4":
      return "P4 · Low";
    default:
      return priority;
  }
}

export function formatPriorityDescription(priority: string): string {
  switch (priority) {
    case "P1":
      return "Organization-wide impact with work blocked.";
    case "P2":
      return "Team work blocked, or organization-wide work degraded.";
    case "P3":
      return "Blocked or degraded work with limited scope.";
    case "P4":
      return "Routine request or no evidence of higher impact or disruption.";
    default:
      return "Priority assigned from confirmed impact and urgency.";
  }
}

export function formatTicketAction(
  action: TicketAllowedAction,
  category?: Category | null,
): string {
  switch (action) {
    case "start":
      return category === "software" ? "Start investigation" : "Start fulfillment";
    case "complete":
      return "Allocate and fulfill";
    case "record_work":
      return "Add work note";
    case "resolve":
      return "Mark resolved";
    case "revise":
      return "Revise request";
    case "reconcile":
      return "Verify fulfillment state";
    case "retry":
      return "Retry fulfillment";
    case "close_failed":
      return "Close as failed";
  }
}

const FIELD_LABELS: Record<string, string> = {
  item: "Equipment item",
  quantity: "Quantity (1–5)",
  justification: "Business justification",
  application_name: "Application",
  level: "Access level",
  product: "Software product",
  symptom: "Symptoms",
  environment: "Environment",
  reported_impact: "Impact scope",
  reported_urgency: "Work disruption",
  priority_evidence: "Priority evidence",
  intent: "Request type",
  edit: "Requested change",
};

export function formatFieldName(field: string): string {
  return FIELD_LABELS[field] ?? field.replaceAll("_", " ");
}

const ACTION_LABELS: Record<string, string> = {
  created: "Ticket created",
  revised: "Request revised",
  assigned: "Assigned to IT Support",
  approval_requested: "Approval requested",
  approved: "Approved",
  rejected: "Rejected",
  invalidated: "Approval superseded",
  rerouted: "Approval rerouted",
  started: "Fulfillment started",
  work_recorded: "Work note added",
  resolved: "Marked resolved",
  fulfillment_attempted: "Fulfillment attempted",
  fulfilled: "Fulfilled",
  needs_attention: "Needs attention",
  reconciled: "Fulfillment state verified",
  retried: "Fulfillment retried",
  failed: "Closed as failed",
};

export function formatTimelineAction(action: string, category?: Category | null): string {
  if (action === "started") {
    return category === "software" ? "Investigation started" : "Fulfillment started";
  }
  return ACTION_LABELS[action] ?? action.replaceAll("_", " ");
}

export function formatStatusTransition(
  fromStatus: string | null | undefined,
  toStatus: string | null | undefined,
): string | null {
  if (!fromStatus && !toStatus) return null;
  if (fromStatus && toStatus) {
    return fromStatus === toStatus ? null : `${fromStatus} → ${toStatus}`;
  }
  return toStatus ?? fromStatus ?? null;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DOC_VERSION_RE = /^([a-z0-9][a-z0-9-]{0,127})#v([1-9]\d*)$/;

export type ParsedCitationRef =
  | { kind: "chunk"; chunkId: string }
  | { kind: "document"; slug: string; version: number }
  | { kind: "unresolvable"; raw: string };

export function parseCitationRef(ref: string): ParsedCitationRef {
  const trimmed = ref.trim();
  if (UUID_RE.test(trimmed)) {
    return { kind: "chunk", chunkId: trimmed };
  }
  const docMatch = DOC_VERSION_RE.exec(trimmed);
  if (docMatch) {
    return {
      kind: "document",
      slug: docMatch[1],
      version: Number.parseInt(docMatch[2], 10),
    };
  }
  return { kind: "unresolvable", raw: trimmed };
}

export function formatUnresolvableCitationLabel(ref: string): string {
  const parsed = parseCitationRef(ref);
  if (parsed.kind === "document") {
    const title = parsed.slug
      .split("-")
      .filter(Boolean)
      .map((word) => word[0].toUpperCase() + word.slice(1))
      .join(" ");
    return `${title} (Version ${parsed.version})`;
  }
  if (parsed.kind === "chunk") {
    return `#${shortId(parsed.chunkId)}`;
  }
  return parsed.raw || "Unknown source";
}

export function formatCitationChipLabel(
  index: number,
  ref: string,
  passage?: { title: string; section: string } | null,
): string {
  const prefix = `Source ${index + 1}`;
  if (passage) {
    return `${prefix} · ${passage.title} — ${passage.section}`;
  }
  return `${prefix} · ${formatUnresolvableCitationLabel(ref)}`;
}

export type BadgeTone = "neutral" | "info" | "warning" | "success" | "danger";

export function statusTone(status: string): BadgeTone {
  switch (status) {
    case "Fulfilled":
    case "Resolved":
    case "Approved":
    case "approved":
    case "ready_to_submit":
    case "submitted":
      return "success";
    case "Pending approval":
    case "pending":
    case "In progress":
    case "Open":
    case "collecting":
      return "info";
    case "Needs attention":
    case "ready_to_escalate":
      return "warning";
    case "Rejected":
    case "rejected":
    case "Failed":
      return "danger";
    default:
      return "neutral";
  }
}

export function priorityTone(priority: string): BadgeTone {
  switch (priority) {
    case "P1":
      return "danger";
    case "P2":
      return "warning";
    case "P3":
      return "info";
    default:
      return "neutral";
  }
}
