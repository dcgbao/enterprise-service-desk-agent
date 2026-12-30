import { AppShell } from "../../../components/AppShell";
import { ApprovalDetailView } from "../../../components/ApprovalDetailView";

export default async function ApprovalDetailPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return (
    <AppShell requiredRole="approver">
      <ApprovalDetailView approvalId={id} />
    </AppShell>
  );
}
