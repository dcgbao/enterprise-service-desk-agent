import { Suspense } from "react";

import { AppShell } from "../../components/AppShell";
import { RequesterWorkspace } from "../../components/RequesterWorkspace";

export default function RequestsPage() {
  return (
    <AppShell requiredRole="requester">
      <Suspense
        fallback={
          <div className="card">
            <div className="empty-state">Loading workspace...</div>
          </div>
        }
      >
        <RequesterWorkspace />
      </Suspense>
    </AppShell>
  );
}
