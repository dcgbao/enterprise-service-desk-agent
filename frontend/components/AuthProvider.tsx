"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import { ApiError, api, performVerifiedSignOut } from "../lib/api";
import type { CurrentUser } from "../lib/types";

export type LogoutState = "idle" | "pending" | "uncertain";

interface AuthContextValue {
  user: CurrentUser | null;
  loading: boolean;
  logoutState: LogoutState;
  logoutError: string | null;
  sessionNotice: string | null;
  signIn: (login: string, password: string) => Promise<CurrentUser>;
  signOut: () => Promise<boolean>;
  refreshSession: () => Promise<CurrentUser | null>;
  handleUnauthorized: (notice?: string) => void;
  clearNotice: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  // Keep user identity and CSRF token strictly in memory; never persist to Web Storage.
  const [user, setUser] = useState<CurrentUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [logoutState, setLogoutState] = useState<LogoutState>("idle");
  const [logoutError, setLogoutError] = useState<string | null>(null);
  const [sessionNotice, setSessionNotice] = useState<string | null>(null);

  const refreshSession = useCallback(async (): Promise<CurrentUser | null> => {
    try {
      const current = await api.getMe();
      setUser(current);
      setLogoutState("idle");
      setLogoutError(null);
      return current;
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        setUser(null);
        setLogoutState("idle");
        setLogoutError(null);
        return null;
      }
      setUser(null);
      setSessionNotice("Unable to verify the current session. Retry or sign in.");
      return null;
    }
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const current = await api.getMe();
        if (active) setUser(current);
      } catch (error) {
        if (active) {
          setUser(null);
          if (!(error instanceof ApiError && error.status === 401)) {
            setSessionNotice("Unable to reach the authentication service.");
          }
        }
      } finally {
        if (active) setLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const signIn = useCallback(async (login: string, password: string): Promise<CurrentUser> => {
    const authenticated = await api.login(login, password);
    setUser(authenticated);
    setLogoutState("idle");
    setLogoutError(null);
    setSessionNotice(null);
    return authenticated;
  }, []);

  const signOut = useCallback(async (): Promise<boolean> => {
    setLogoutState("pending");
    setLogoutError(null);
    const outcome = await performVerifiedSignOut(user?.csrf_token, {
      logout: (token) => api.logout(token),
      getMe: () => api.getMe(),
    });
    if (outcome.status === "signed_out") {
      setUser(null);
      setLogoutState("idle");
      setLogoutError(null);
      return true;
    }
    if (outcome.refreshedUser) {
      setUser(outcome.refreshedUser);
    }
    setLogoutState("uncertain");
    setLogoutError(outcome.error);
    return false;
  }, [user]);

  const handleUnauthorized = useCallback((notice?: string) => {
    setUser(null);
    setLogoutState("idle");
    setLogoutError(null);
    setSessionNotice(notice ?? "Your session has expired. Sign in again to continue.");
  }, []);

  const clearNotice = useCallback(() => {
    setSessionNotice(null);
  }, []);

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      loading,
      logoutState,
      logoutError,
      sessionNotice,
      signIn,
      signOut,
      refreshSession,
      handleUnauthorized,
      clearNotice,
    }),
    [
      user,
      loading,
      logoutState,
      logoutError,
      sessionNotice,
      signIn,
      signOut,
      refreshSession,
      handleUnauthorized,
      clearNotice,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}
