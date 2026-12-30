import type { Category, DraftPhase, Role } from "./types";

export function formatUtcTimestamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return `${date.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

export function shortId(id: string): string {
  return id.length > 8 ? id.slice(0, 8) : id;
}

export function formatRole(role: Role): string {
  switch (role) {
    case "requester":
      return "Requester";
    case "approver":
      return "Approver";
    case "support":
      return "Support";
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
      return "In progress";
  }
}

export function formatPhase(phase: DraftPhase): string {
  switch (phase) {
    case "collecting":
      return "Collecting details";
    case "ready_to_submit":
      return "Ready to confirm";
    case "ready_to_escalate":
      return "Ready to escalate";
    case "submitted":
      return "Submitted";
    case "closed":
      return "Closed";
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
  reported_impact: "Impact scope",
  reported_urgency: "Work disruption",
  priority_evidence: "Priority evidence",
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
  invalidated: "Approval invalidated",
  rerouted: "Approval rerouted",
  started: "Fulfillment started",
  work_recorded: "Work recorded",
  resolved: "Resolved",
  fulfillment_attempted: "Fulfillment attempted",
  fulfilled: "Fulfilled",
  needs_attention: "Needs attention",
  reconciled: "Reconciled",
  retried: "Retried",
  failed: "Failed",
};

export function formatTimelineAction(action: string): string {
  return ACTION_LABELS[action] ?? action.replaceAll("_", " ");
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
