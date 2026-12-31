"use client";

import type { BadgeTone } from "../lib/format";

interface StatusBadgeProps {
  label: string;
  tone?: BadgeTone;
  dot?: boolean;
}

export function StatusBadge({ label, tone = "neutral", dot = false }: StatusBadgeProps) {
  const toneClass = tone === "neutral" ? "" : ` badge-${tone}`;
  return (
    <span className={`badge${toneClass}`}>
      {dot && <span className="badge-dot" aria-hidden="true" />}
      {label}
    </span>
  );
}
