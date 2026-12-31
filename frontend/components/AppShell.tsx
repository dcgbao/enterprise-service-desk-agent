"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useState, type FormEvent, type ReactNode } from "react";

import { ApiError, defaultWorkspacePath, describeApiError } from "../lib/api";
import { formatRole } from "../lib/format";
import type { Role } from "../lib/types";
import { useAuth } from "./AuthProvider";

interface SignInViewProps {
  onSignedIn?: (roles: readonly Role[]) => void;
}

function userInitials(displayName: string): string {
  const parts = displayName.trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
}

export function SignInView({ onSignedIn }: SignInViewProps) {
  const { signIn, sessionNotice, clearNotice } = useAuth();
  const [login, setLogin] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    const trimmed = login.trim();
    if (!trimmed || !password) {
      setError("Enter both login and password.");
      return;
    }
    setSubmitting(true);
    setError(null);
    clearNotice();
    try {
      const authenticated = await signIn(trimmed, password);
      setPassword("");
      onSignedIn?.(authenticated.roles);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setError("Invalid login or password.");
      } else {
        setError(describeApiError(err, "Sign-in failed."));
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="auth-center">
      <section className="auth-card" aria-labelledby="signin-heading">
        <div className="auth-brand">
          <span className="brand-mark brand-mark-lg" aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 18 18" fill="none">
              <rect x="2" y="2.75" width="14" height="10" rx="2" stroke="currentColor" strokeWidth="1.6" />
              <path d="M6.25 15.5h5.5" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
              <path d="M5.5 7h7M5.5 9.75h4.25" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
            </svg>
          </span>
          <div>
            <div className="auth-brand-title">Enterprise Service Desk</div>
            <div className="auth-brand-sub">IT Operations &amp; Access Portal</div>
          </div>
        </div>
        <h1 id="signin-heading">Sign in</h1>
        <p>Sign in with your corporate credentials to access your assigned workspaces.</p>

        {sessionNotice && (
          <div className="notice notice-warning" role="status" aria-live="polite">
            {sessionNotice}
          </div>
        )}
        {error && (
          <div className="notice notice-danger" role="alert">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} noValidate>
          <div className="field">
            <label htmlFor="login-input">Login</label>
            <input
              id="login-input"
              name="login"
              type="text"
              className="input"
              autoComplete="username"
              value={login}
              onChange={(e) => setLogin(e.target.value)}
              disabled={submitting}
              required
            />
          </div>

          <div className="field">
            <label htmlFor="password-input">Password</label>
            <input
              id="password-input"
              name="password"
              type="password"
              className="input"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={submitting}
              required
            />
          </div>

          <button type="submit" className="btn btn-primary" style={{ width: "100%" }} disabled={submitting}>
            {submitting ? "Signing in..." : "Sign in"}
          </button>
        </form>
      </section>
    </div>
  );
}

interface AppShellProps {
  requiredRole?: Role;
  children: ReactNode;
}

export function AppShell({ requiredRole, children }: AppShellProps) {
  const { user, loading, logoutState, logoutError, signOut } = useAuth();
  const pathname = usePathname();
  const router = useRouter();

  const logoutActive = logoutState !== "idle";

  async function handleSignOut() {
    if (logoutState === "pending") return;
    const confirmedSignedOut = await signOut();
    if (confirmedSignedOut) {
      router.push("/");
    }
  }

  const navItems: { href: string; label: string; role: Role; active: boolean }[] = [];
  if (user && !logoutActive) {
    if (user.roles.includes("requester")) {
      navItems.push({
        href: "/requests",
        label: "Requests",
        role: "requester",
        active: pathname === "/requests",
      });
    }
    if (user.roles.includes("approver")) {
      navItems.push({
        href: "/approvals",
        label: "Approvals",
        role: "approver",
        active: pathname === "/approvals" || pathname.startsWith("/approvals/"),
      });
    }
    if (user.roles.includes("support")) {
      navItems.push({
        href: "/support",
        label: "IT Support",
        role: "support",
        active: pathname === "/support",
      });
    }
  }

  return (
    <div className="shell">
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>
      <header className="topbar">
        <div className="topbar-inner">
          <div className="topbar-left">
            <Link
              href={user && !logoutActive ? defaultWorkspacePath(user.roles) : "/"}
              className="brand"
            >
              <span className="brand-mark" aria-hidden="true">
                <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                  <rect x="1.5" y="2.5" width="13" height="9" rx="1.75" stroke="currentColor" strokeWidth="1.5" />
                  <path d="M5.5 14h5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
                  <path d="M5 6.5h6M5 9h3.5" stroke="currentColor" strokeWidth="1.35" strokeLinecap="round" />
                </svg>
              </span>
              <span className="brand-text">
                <span className="brand-title">Service Desk</span>
                <span className="brand-env">IT Portal</span>
              </span>
            </Link>

            {user && !logoutActive && (
              <nav className="nav-links" aria-label="Workspaces">
                {navItems.map((item) => (
                  <Link
                    key={item.href}
                    href={item.href}
                    className="nav-link"
                    aria-current={item.active ? "page" : undefined}
                  >
                    {item.label}
                  </Link>
                ))}
              </nav>
            )}
          </div>

          {user && !logoutActive && (
            <div className="user-bar">
              <div className="user-meta">
                <span className="user-avatar" aria-hidden="true">
                  {userInitials(user.display_name)}
                </span>
                <span className="user-name">{user.display_name}</span>
                {user.roles.map((role) => (
                  <span key={role} className="role-pill">
                    {formatRole(role)}
                  </span>
                ))}
              </div>
              <button
                type="button"
                className="btn btn-topbar btn-sm"
                onClick={() => void handleSignOut()}
                disabled={logoutState !== "idle"}
              >
                Sign out
              </button>
            </div>
          )}
        </div>
      </header>

      <main id="main-content" className="main-container">
        {logoutState === "pending" ? (
          <div className="auth-center">
            <section className="auth-card" role="status" aria-live="polite">
              <h1>Signing out</h1>
              <p>Revoking your session on the server...</p>
            </section>
          </div>
        ) : logoutState === "uncertain" ? (
          <div className="auth-center">
            <section className="auth-card" aria-labelledby="signout-uncertain-heading">
              <h1 id="signout-uncertain-heading">Sign-out unconfirmed</h1>
              <p>Workspace content is hidden until session revocation is confirmed.</p>
              <div className="notice notice-danger" role="alert">
                {logoutError ?? "Unable to confirm sign-out. Retry to revoke your session."}
              </div>
              <button
                type="button"
                className="btn btn-primary"
                style={{ width: "100%" }}
                onClick={() => void handleSignOut()}
              >
                Retry sign-out
              </button>
            </section>
          </div>
        ) : loading ? (
          <div className="card">
            <div className="empty-state" role="status" aria-live="polite">
              Checking session...
            </div>
          </div>
        ) : !user ? (
          <SignInView
            onSignedIn={(roles) => {
              if (pathname === "/") {
                router.replace(defaultWorkspacePath(roles));
              }
            }}
          />
        ) : requiredRole && !user.roles.includes(requiredRole) ? (
          <section className="card">
            <div className="card-body">
              <h1 style={{ marginTop: 0, fontSize: 18 }}>Workspace unavailable</h1>
              <p className="muted">
                Your current account does not hold the {formatRole(requiredRole)} role.
              </p>
              {navItems.length > 0 && (
                <Link href={navItems[0].href} className="btn btn-primary">
                  Open {navItems[0].label}
                </Link>
              )}
            </div>
          </section>
        ) : (
          children
        )}
      </main>
    </div>
  );
}
