"use client";

import { useEffect, useRef, useState } from "react";

import { ApiError, api, describeApiError } from "../lib/api";
import { formatUnresolvableCitationLabel, parseCitationRef, shortId } from "../lib/format";
import type { KnowledgePassage } from "../lib/types";
import { useAuth } from "./AuthProvider";
import { StatusBadge } from "./StatusBadge";

interface CitationInspectorProps {
  chunkId: string | null;
  onClose: () => void;
}

export function CitationInspector({ chunkId, onClose }: CitationInspectorProps) {
  const { handleUnauthorized } = useAuth();
  const [passage, setPassage] = useState<KnowledgePassage | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const cacheRef = useRef<Map<string, KnowledgePassage>>(new Map());
  const requestIdRef = useRef(0);

  useEffect(() => {
    if (!chunkId) {
      setPassage(null);
      setError(null);
      setLoading(false);
      return;
    }

    const cached = cacheRef.current.get(chunkId);
    if (cached) {
      setPassage(cached);
      setError(null);
      setLoading(false);
      return;
    }

    const parsed = parseCitationRef(chunkId);
    if (parsed.kind === "unresolvable") {
      setPassage(null);
      setError("This citation reference cannot be resolved.");
      setLoading(false);
      return;
    }

    const reqId = ++requestIdRef.current;
    setLoading(true);
    setError(null);
    setPassage(null);

    void (async () => {
      try {
        const fetched = await api.resolveCitation(chunkId);
        if (requestIdRef.current !== reqId) return;
        cacheRef.current.set(chunkId, fetched);
        setPassage(fetched);
      } catch (err) {
        if (requestIdRef.current !== reqId) return;
        if (err instanceof ApiError && err.status === 401) {
          handleUnauthorized();
          return;
        }
        setError(describeApiError(err, "Unable to load cited knowledge passage."));
      } finally {
        if (requestIdRef.current === reqId) {
          setLoading(false);
        }
      }
    })();
  }, [chunkId, handleUnauthorized]);

  useEffect(() => {
    if (!chunkId) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        onClose();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [chunkId, onClose]);

  if (!chunkId) return null;

  return (
    <section
      className="card citation-panel"
      aria-label="Knowledge source citation"
      aria-live="polite"
    >
      <div className="card-header">
        <div className="citation-panel-title">
          <h3>Cited Source</h3>
          <span className="mono muted">
            {passage
              ? `#${shortId(passage.chunk_id)}`
              : formatUnresolvableCitationLabel(chunkId)}
          </span>
        </div>
        <button type="button" className="btn btn-sm" onClick={onClose}>
          Close
        </button>
      </div>
      <div className="card-body">
        {loading ? (
          <p className="muted" style={{ margin: 0 }} role="status">
            Loading cited passage...
          </p>
        ) : error ? (
          <div className="notice notice-danger" style={{ marginBottom: 0 }} role="alert">
            <span>{error}</span>
          </div>
        ) : passage ? (
          <div className="stack" style={{ gap: 12 }}>
            <div className="citation-meta">
              <div className="citation-doc-title">{passage.title}</div>
              <div className="action-group">
                <StatusBadge label={`Version ${passage.version}`} tone="info" />
                <span className="badge">{passage.section}</span>
                <span className="mono muted">{passage.slug}</span>
              </div>
            </div>
            <blockquote className="citation-excerpt">{passage.text}</blockquote>
          </div>
        ) : null}
      </div>
    </section>
  );
}
