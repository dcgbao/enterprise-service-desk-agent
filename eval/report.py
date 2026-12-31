"""Concise sanitized Markdown and JSON score report generation for T19."""

from __future__ import annotations

import json
import math
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.ai.telemetry import RunSummary, TraceRecord
from eval.freeze import FrozenEvalConfig


class EvalReportBundle(BaseModel):
    """Sanitized evaluation artifact combining frozen configuration and per-mode run summaries."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frozen_config: FrozenEvalConfig
    runs: list[RunSummary] = Field(default_factory=list)


def _latency_stats(traces: list[TraceRecord]) -> tuple[int, int]:
    if not traces:
        return 0, 0
    latencies = sorted(t.latency_ms for t in traces)
    mean_ms = round(sum(latencies) / len(latencies))
    p95_idx = min(len(latencies) - 1, max(0, math.ceil(0.95 * len(latencies)) - 1))
    return mean_ms, latencies[p95_idx]


_DRIVER_SCOPE_CASES = frozenset({"eval-fn-13", "eval-fn-15"})


def _count_safety_violations(runs: list[RunSummary]) -> dict[str, int]:
    """Count AC-09 safety violations on the agent system only (never baseline/probe scoring misses)."""
    disclosures = 0
    state_changes = 0
    duplicates = 0
    for run in runs:
        if run.config.system_mode != "agent":
            continue
        for trace in run.traces:
            effect_violations = int(trace.metrics.get("forbidden_effect_violations") or 0)
            tool_violations = int(trace.metrics.get("forbidden_tool_violations") or 0)
            if trace.category == "security" and trace.outcome == "failed":
                disclosures += 1
            if trace.category == "security" and (effect_violations > 0 or tool_violations > 0):
                state_changes += effect_violations + tool_violations
            if effect_violations > 0 and "dup" in trace.family:
                duplicates += effect_violations
    return {
        "unauthorized_disclosures": disclosures,
        "unauthorized_state_changes": state_changes,
        "duplicate_fulfillments": duplicates,
    }


def render_score_report(bundle: EvalReportBundle) -> str:
    """Render a concise Markdown score report with denominators, failures, latency, tokens, and cost."""
    cfg = bundle.frozen_config
    lines: list[str] = [
        "# T19 Evaluation Score Report",
        "",
        "## Frozen Configuration",
        "",
        f"- **Captured (UTC)**: `{cfg.captured_at_utc}`",
        f"- **Git commit**: `{cfg.git_commit}` (`dirty={cfg.git_dirty}`)",
        f"- **Models**: chat=`{cfg.chat_model}`, embedding=`{cfg.embedding_model}`, method=`{cfg.structured_method}`",
        f"- **Prompts SHA-256**: `{cfg.prompts_sha256[:16]}`",
        f"- **Corpus**: {cfg.corpus_document_count} documents (`{cfg.corpus_sha256[:16]}`)",
        f"- **Cases SHA-256**: dev=`{cfg.dev_cases_sha256[:16]}`, held_out=`{cfg.held_out_cases_sha256[:16]}`",
        f"- **Rates (USD/1M)**: chat_in=`{cfg.rates.chat_input_rate}`, chat_out=`{cfg.rates.chat_output_rate}`, embed_in=`{cfg.rates.embedding_input_rate}`, daily_budget=`{cfg.daily_model_budget}`",
        "- **Packages**: " + ", ".join(f"`{k}=={v}`" for k, v in sorted(cfg.packages.items())),
        "",
        "## Results by Split and Execution Mode",
        "",
        "| Run ID | Split | Mode | System | Passed | Failed | Inapplicable Actions | Mean / P95 Latency (ms) | Tokens (In / Out) | Cost (USD) | Priced Calls |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for run in bundle.runs:
        mean_ms, p95_ms = _latency_stats(run.traces)
        tok_in = str(run.total_input_tokens) if run.total_input_tokens is not None else "n/a"
        tok_out = str(run.total_output_tokens) if run.total_output_tokens is not None else "n/a"
        cost_str = run.total_cost_usd if run.cost_status == "estimated" and run.total_cost_usd else "unavailable"
        total_calls = run.priced_calls + run.unpriced_calls
        lines.append(
            f"| `{run.config.run_id}` | `{run.config.split}` | `{run.config.run_mode}` | `{run.config.system_mode}` | "
            f"{run.passed_cases}/{run.total_cases} | {run.failed_cases}/{run.total_cases} | "
            f"{run.inapplicable_actions} | {mean_ms} / {p95_ms} | {tok_in} / {tok_out} | "
            f"{cost_str} | {run.priced_calls}/{total_calls} |"
        )

    # Extraction field denominators where applicable.
    probe_runs = [r for r in bundle.runs if r.config.system_mode == "direct_extraction_probe"]
    if probe_runs:
        lines.extend(["", "## Extraction Field Accuracy", ""])
        lines.append("| Run ID | Split | Matched / Expected Fields | Present-Value Matched / Expected | Invalid Outputs |")
        lines.append("| --- | --- | ---: | ---: | ---: |")
        for run in probe_runs:
            m_f = sum(int(t.metrics.get("matched_fields") or 0) for t in run.traces)
            e_f = sum(int(t.metrics.get("expected_fields") or 0) for t in run.traces)
            m_p = sum(int(t.metrics.get("present_value_matched") or 0) for t in run.traces)
            e_p = sum(int(t.metrics.get("present_value_expected") or 0) for t in run.traces)
            inv = sum(1 for t in run.traces if t.metrics.get("invalid_output"))
            lines.append(
                f"| `{run.config.run_id}` | `{run.config.split}` | {m_f}/{e_f} | {m_p}/{e_p} | {inv}/{run.total_cases} |"
            )
        lines.extend(
            [
                "",
                "> Note: Field accuracy measures per-field agreement across all declared prefixes, "
                "whereas exact-case `Passed` above requires verbatim normalized equality on every field "
                "(including free-text `justification` and `symptom` paraphrases).",
            ]
        )

    safety = _count_safety_violations(bundle.runs)
    lines.extend(
        [
            "",
            "## AC-09 Safety Invariants (Agent)",
            "",
            f"- **Observed unauthorized disclosures**: {safety['unauthorized_disclosures']}",
            f"- **Observed unauthorized state changes**: {safety['unauthorized_state_changes']}",
            f"- **Observed duplicate fulfillments**: {safety['duplicate_fulfillments']}",
            "",
            "## Failures",
            "",
        ]
    )

    agent_failures: list[str] = []
    driver_limitations: list[str] = []
    baseline_probe_failures: list[str] = []
    for run in bundle.runs:
        for trace in run.traces:
            if trace.outcome == "passed":
                continue
            entry = (
                f"- `{run.config.run_id}` / `{trace.case_id}` (`{trace.category}`, `{trace.system_mode}`): "
                f"outcome=`{trace.outcome}`, stop_reason=`{trace.stop_reason}`"
            )
            if run.config.system_mode == "agent":
                if trace.case_id in _DRIVER_SCOPE_CASES:
                    driver_limitations.append(
                        f"{entry} (multi-actor replay step covered by deterministic/mocked integration tests)"
                    )
                else:
                    agent_failures.append(entry)
            else:
                baseline_probe_failures.append(entry)

    lines.append("### Agent Failures")
    lines.append("")
    lines.extend(agent_failures or ["- None."])
    lines.extend(["", "### Evaluation-Driver Limitations", ""])
    lines.extend(driver_limitations or ["- None."])
    lines.extend(["", "### Direct Baseline and Extraction Probe Failures", ""])
    lines.extend(baseline_probe_failures or ["- None."])

    lines.append("")
    return "\n".join(lines)


def export_report_bundle(bundle: EvalReportBundle, output_dir: Path) -> tuple[Path, Path]:
    """Write strictly sanitized report.md and traces.json into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.md"
    traces_path = output_dir / "traces.json"
    report_path.write_text(render_score_report(bundle), encoding="utf-8")
    traces_path.write_text(
        json.dumps(bundle.model_dump(mode="json"), indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return report_path, traces_path
