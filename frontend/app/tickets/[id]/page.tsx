import { Suspense } from "react";

import { AppShell } from "../../../components/AppShell";
import { TicketDetailView } from "../../../components/TicketDetailView";

export default async function TicketDetailPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return (
    <AppShell>
      <Suspense
        fallback={
          <div className="card">
            <div className="empty-state">Loading ticket...</div>
          </div>
        }
      >
        <TicketDetailView ticketId={id} />
      </Suspense>
    </AppShell>
  );
}
