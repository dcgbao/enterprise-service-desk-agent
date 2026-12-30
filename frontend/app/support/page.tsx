import { AppShell } from "../../components/AppShell";
import { SupportWorkspace } from "../../components/SupportWorkspace";

export default function SupportPage() {
  return (
    <AppShell requiredRole="support">
      <SupportWorkspace />
    </AppShell>
  );
}
