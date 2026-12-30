"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";

import { AppShell } from "../components/AppShell";
import { useAuth } from "../components/AuthProvider";
import { defaultWorkspacePath } from "../lib/api";

function HomeRedirect() {
  const { user } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (user && user.roles.length > 0) {
      router.replace(defaultWorkspacePath(user.roles));
    }
  }, [user, router]);

  if (user && user.roles.length === 0) {
    return (
      <section className="card">
        <div className="card-body">
          <h1 style={{ marginTop: 0, fontSize: 18 }}>No workspaces assigned</h1>
          <p className="muted" style={{ marginBottom: 0 }}>
            Your account does not currently have an active service desk role.
          </p>
        </div>
      </section>
    );
  }

  return (
    <div className="card">
      <div className="empty-state" role="status" aria-live="polite">
        Opening workspace...
      </div>
    </div>
  );
}

export default function HomePage() {
  return (
    <AppShell>
      <HomeRedirect />
    </AppShell>
  );
}
