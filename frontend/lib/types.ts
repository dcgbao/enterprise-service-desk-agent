export type Role = "requester" | "support" | "approver";

export interface CurrentUser {
  user_id: string;
  display_name: string;
  roles: Role[];
  csrf_token: string;
}

export type DraftPhase =
  | "collecting"
  | "ready_to_submit"
  | "ready_to_escalate"
  | "submitted"
  | "closed";

export type Category = "equipment" | "software" | "access";

export type TurnAction = "text" | "clarification" | "edit" | "cancel" | "resolution_feedback";

export type ConversationAllowedAction =
  | "text"
  | "clarification"
  | "edit"
  | "cancel"
  | "submit"
  | "retry";

export interface TurnRequest {
  turn_id: string;
  draft_version: number;
  phase: DraftPhase;
  action: TurnAction;
  text: string | null;
  resolved?: boolean | null;
}

export interface ConversationInfo {
  conversation_id: string;
  created_at: string;
}

export interface DisplayMessage {
  turn_id: string;
  sequence: number;
  speaker: "requester" | "agent" | "system";
  text: string;
  citations: string[];
}

export interface DraftPreview {
  category: Category | null;
  item: string | null;
  quantity: number | null;
  justification: string | null;
  application_name: string | null;
  level: string | null;
  product: string | null;
  symptoms: string | null;
  environment: string | null;
  reported_impact: string | null;
  reported_urgency: string | null;
  priority_evidence: string | null;
  priority: string;
  response_hours: number;
  disposition_hours: number;
}

export interface ConversationView extends ConversationInfo {
  ticket_id: string | null;
  draft_version: number;
  phase: DraftPhase;
  draft: DraftPreview | null;
  missing_fields: string[];
  messages: DisplayMessage[];
  allowed_actions: ConversationAllowedAction[];
  outcome: string | null;
  pending_input: TurnRequest | null;
}

export interface ConfirmTicketRequest {
  conversation_id: string;
  draft_version: number;
  confirmed: true;
  intent: "submit" | "escalate";
}

export interface ConfirmTicketResponse {
  ticket_id: string | null;
  approval_id: string | null;
  conversation_id: string;
  draft_version: number;
  revision: number | null;
  ticket_version: number | null;
  result_code: "created" | "already_held";
}

export type ApprovalAction = "approve" | "reject";

export interface ApprovalDetail {
  approval_id: string;
  ticket_id: string;
  category: "equipment" | "access";
  revision: number;
  current_rev: number;
  ticket_version: number;
  ticket_status: string;
  decision: "pending" | "approved" | "rejected";
  decision_reason: string | null;
  decided_at: string | null;
  invalidated_at: string | null;
  requester_id: string;
  requester_display_name: string;
  priority: string;
  response_due_at: string;
  disposition_due_at: string;
  justification: string;
  item_id: string | null;
  item_name: string | null;
  quantity: number | null;
  app_id: string | null;
  app_name: string | null;
  level: string | null;
  allowed_actions: ApprovalAction[];
}

export interface ApprovalDecisionRequest {
  decision: ApprovalAction;
  revision: number;
  ticket_version: number;
  reason?: string | null;
}

export interface ApprovalDecisionResponse {
  approval_id: string;
  ticket_id: string;
  revision: number;
  ticket_version: number;
  result_code: "approved" | "rejected";
}

export type TicketViewScope = "requester" | "support";
export type SupportActionName = "start" | "complete";
export type PriorityLevel = "P1" | "P2" | "P3" | "P4";

export interface TicketSummary {
  view: TicketViewScope;
  ticket_id: string;
  category: Category;
  status: string;
  revision: number;
  ticket_version: number;
  priority: PriorityLevel;
  response_due_at: string;
  disposition_due_at: string;
  updated_at: string;
  allowed_actions: SupportActionName[];
}

export interface TimelineEntry {
  occurred_at: string;
  revision: number;
  action: string;
  from_status: string | null;
  to_status: string | null;
  public_note: string | null;
}

export interface TicketDetail extends TicketSummary {
  item_name: string | null;
  quantity: number | null;
  justification: string | null;
  app_name: string | null;
  level: string | null;
  product: string | null;
  symptoms: string | null;
  environment: string | null;
  timeline: TimelineEntry[];
  allocated_asset_tags: string[];
}

export interface SupportActionRequest {
  action: SupportActionName;
  revision: number;
  ticket_version: number;
}

export interface SupportActionResponse {
  ticket_id: string;
  approval_id: string | null;
  revision: number;
  ticket_version: number;
  result_code: "in_progress" | "fulfilled" | "needs_attention" | "reapproval_required";
}
