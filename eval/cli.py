"""CLI entry point for reproducible T19 evaluation and live cost estimation."""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
from pathlib import Path
import sys

from app.config import ModelSettings, load_model_settings
from eval.freeze import build_frozen_config, estimate_live_run_cost


def _default_offline_settings() -> ModelSettings:
    return ModelSettings(
        openai_api_key="offline-estimate-placeholder",
        chat_input_rate=Decimal("0.75"),
        chat_output_rate=Decimal("4.50"),
        embedding_input_rate=Decimal("0.02"),
        daily_model_budget=Decimal("0.50"),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="T19 Enterprise Service Desk Evaluation Runner")
    parser.add_argument(
        "--split",
        choices=("dev", "held_out", "all"),
        default="dev",
        help="Benchmark split to evaluate (keep dev and held_out separate).",
    )
    parser.add_argument(
        "--mode",
        choices=("mocked", "live", "deterministic_auth", "injected_failure"),
        default="mocked",
        help="Execution mode.",
    )
    parser.add_argument(
        "--system",
        choices=("agent", "direct_baseline", "direct_extraction_probe", "compare"),
        default="compare",
        help="System under test.",
    )
    parser.add_argument(
        "--estimate-only",
        action="store_true",
        help="Print frozen config summary and live call/cost estimate without running paid calls.",
    )
    parser.add_argument(
        "--authorize-live-budget",
        action="store_true",
        help="Explicit operator authorization required before making live paid OpenAI calls.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Optional directory to write sanitized report.md and traces.json.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    loaded = load_model_settings()
    settings = loaded or _default_offline_settings()
    frozen = build_frozen_config(settings)

    if args.estimate_only:
        estimate = estimate_live_run_cost(settings, split=args.split)
        print(
            json.dumps(
                {
                    "frozen_config": frozen.model_dump(mode="json"),
                    "live_estimate": estimate.model_dump(mode="json"),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.mode == "live" and not args.authorize_live_budget:
        print(
            "Refusing live evaluation: pass --authorize-live-budget to confirm paid OpenAI API usage.",
            file=sys.stderr,
        )
        return 2

    if args.mode == "live":
        if loaded is None:
            print(
                "Refusing live evaluation: OPENAI_API_KEY and model settings must be exported in the environment.",
                file=sys.stderr,
            )
            return 2
        if (
            loaded.chat_input_rate is None
            or loaded.chat_output_rate is None
            or loaded.embedding_input_rate is None
            or loaded.daily_model_budget is None
        ):
            print(
                "Refusing live evaluation: CHAT_INPUT_RATE, CHAT_OUTPUT_RATE, EMBEDDING_INPUT_RATE, and DAILY_MODEL_BUDGET must be configured.",
                file=sys.stderr,
            )
            return 2

        from eval.agent_driver import (
            IsolatedCasePool,
            disposable_eval_postgres,
            run_isolated_split,
        )
        from eval.report import EvalReportBundle, export_report_bundle, render_score_report

        systems = (
            ("direct_baseline", "direct_extraction_probe", "agent")
            if args.system == "compare"
            else (args.system,)
        )
        runs = []
        with disposable_eval_postgres() as init_settings:
            pool = IsolatedCasePool(
                init_settings,
                model_settings=settings,
                budget_authorized=True,
            )
            for sys_mode in systems:
                runs.append(
                    run_isolated_split(
                        pool,
                        settings,
                        split=args.split,
                        run_id=f"t19-{args.split}-live-{sys_mode}",
                        run_mode="live",
                        system_mode=sys_mode,  # type: ignore[arg-type]
                        budget_authorized=True,
                    )
                )
        bundle = EvalReportBundle(frozen_config=frozen, runs=runs)
        if args.output_dir is not None:
            report_path, traces_path = export_report_bundle(bundle, args.output_dir)
            print(f"Wrote sanitized report to {report_path} and traces to {traces_path}")
        else:
            print(render_score_report(bundle))
        return 0

    print(
        "Use pytest tests/test_eval_t19.py for offline/mocked verification or run with "
        "--mode live --authorize-live-budget after explicit operator approval.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
