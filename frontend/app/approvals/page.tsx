import { AppShell } from "../../components/AppShell";
import { ApproverWorkspace } from "../../components/ApproverWorkspace";

export default function ApprovalsPage() {
  return (
    <AppShell requiredRole="approver">
      <ApproverWorkspace />
    </AppShell>
  );
}
