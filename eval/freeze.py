"""Reproducible frozen evaluation configuration and live cost/budget estimator for T19."""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal
import hashlib
from importlib import metadata as importlib_metadata
from pathlib import Path
import subprocess
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.ai.limits import Rates
from app.ai.telemetry import RateSnapshot, utc_now_iso
from app.ai.tokens import embedding_token_count
from app.config import ModelSettings
from app.retrieval.chunks import chunk_document
from app.retrieval.corpus import read_corpus
from app.retrieval.ingest import _batches
from eval.runner import filter_cases_for_mode
from eval.schema import CASES_DIR, SplitName, load_all_cases, load_split

TRACKED_PACKAGES: tuple[str, ...] = (
    "fastapi",
    "langgraph",
    "langchain-openai",
    "openai",
    "pydantic",
    "sqlalchemy",
    "psycopg",
    "pgvector",
)


class FrozenEvalConfig(BaseModel):
    """Frozen, secret-free manifest of model, prompts, corpus, cases, and package versions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    captured_at_utc: str
    git_commit: str
    git_dirty: bool
    chat_model: str
    embedding_model: str
    structured_method: str
    model_input_tokens: int
    chat_output_tokens: int
    turn_seconds: int
    provider_timeout_seconds: int
    provider_attempts: int
    provider_retries: int
    intake_prompt_version: str | None = None
    grounding_prompt_version: str | None = None
    prompts_sha256: str = Field(min_length=64, max_length=64)
    corpus_sha256: str = Field(min_length=64, max_length=64)
    corpus_document_count: int = Field(ge=0)
    dev_cases_sha256: str = Field(min_length=64, max_length=64)
    held_out_cases_sha256: str = Field(min_length=64, max_length=64)
    packages: dict[str, str]
    rates: RateSnapshot
    daily_model_budget: str | None = None


class LiveCostEstimate(BaseModel):
    """Deterministic upper-bound and realistic cost estimate for a live T19 evaluation run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    split: Literal["dev", "held_out", "all"]
    live_case_count: int
    corpus_ingestion_calls: int
    corpus_ingestion_tokens: int
    baseline_calls_estimate: int
    extraction_probe_calls: int
    agent_chat_calls_estimate: int
    agent_embedding_calls_estimate: int
    total_calls_estimate: int
    worst_case_per_chat_call_usd: str | None
    corpus_ingestion_cost_usd: str | None
    realistic_cost_usd: str | None
    upper_bound_cost_usd: str | None
    recommended_daily_budget_usd: str | None
    pricing_configured: bool


def _sha256_files(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _git_state(repo_root: Path) -> tuple[str, bool]:
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"],
                cwd=repo_root,
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        )
        return sha or "unknown", dirty
    except (OSError, subprocess.SubprocessError):
        return "unknown", False


def _package_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for pkg in TRACKED_PACKAGES:
        try:
            versions[pkg] = importlib_metadata.version(pkg)
        except importlib_metadata.PackageNotFoundError:
            versions[pkg] = "not_installed"
    return versions


def build_frozen_config(
    settings: ModelSettings,
    *,
    repo_root: Path | None = None,
) -> FrozenEvalConfig:
    """Capture a deterministic, secret-free snapshot of the release-candidate eval setup."""
    root = repo_root or Path(__file__).resolve().parents[1]
    prompt_files = [
        root / "backend" / "app" / "ai" / "prompts.py",
        root / "eval" / "baseline.py",
    ]
    knowledge_dir = root / "data" / "knowledge"
    corpus_files = sorted(knowledge_dir.glob("*.v*.md")) if knowledge_dir.is_dir() else []
    dev_file = CASES_DIR / "dev.json"
    held_file = CASES_DIR / "held_out.json"
    git_commit, git_dirty = _git_state(root)

    return FrozenEvalConfig(
        captured_at_utc=utc_now_iso(),
        git_commit=git_commit,
        git_dirty=git_dirty,
        chat_model=settings.chat_model,
        embedding_model=settings.embedding_model,
        structured_method=settings.structured_method,
        model_input_tokens=settings.model_input_tokens,
        chat_output_tokens=settings.chat_output_tokens,
        turn_seconds=settings.turn_seconds,
        provider_timeout_seconds=settings.provider_timeout_seconds,
        provider_attempts=settings.provider_attempts,
        provider_retries=settings.provider_retries,
        intake_prompt_version=settings.intake_prompt_version,
        grounding_prompt_version=settings.grounding_prompt_version,
        prompts_sha256=_sha256_files([p for p in prompt_files if p.is_file()]),
        corpus_sha256=_sha256_files(corpus_files),
        corpus_document_count=len(corpus_files),
        dev_cases_sha256=_sha256_files([dev_file]),
        held_out_cases_sha256=_sha256_files([held_file]),
        packages=_package_versions(),
        rates=RateSnapshot(
            chat_input_rate=(
                str(settings.chat_input_rate) if settings.chat_input_rate is not None else None
            ),
            chat_output_rate=(
                str(settings.chat_output_rate) if settings.chat_output_rate is not None else None
            ),
            embedding_input_rate=(
                str(settings.embedding_input_rate)
                if settings.embedding_input_rate is not None
                else None
            ),
        ),
        daily_model_budget=(
            str(settings.daily_model_budget) if settings.daily_model_budget is not None else None
        ),
    )


def _estimate_corpus_ingestion(
    settings: ModelSettings, knowledge_dir: Path
) -> tuple[int, int]:
    """Count exact T12 ingestion embedding batches and total input tokens offline."""
    if not knowledge_dir.is_dir():
        return 0, 0
    docs = read_corpus(knowledge_dir)
    all_chunks = [
        ((doc.slug, doc.version), chunk)
        for doc in docs
        for chunk in chunk_document(doc)
    ]
    batches = list(_batches(all_chunks, settings.embedding_model, settings.model_input_tokens))
    tokens = sum(
        embedding_token_count(settings.embedding_model, chunk.text)
        for _, chunk in all_chunks
    )
    return len(batches), tokens


def estimate_live_run_cost(
    settings: ModelSettings,
    *,
    split: SplitName | Literal["all"],
    knowledge_dir: Path | None = None,
) -> LiveCostEstimate:
    """Estimate provider call counts, realistic spend, and required daily budget for live T19."""
    raw_cases = load_all_cases() if split == "all" else load_split(split)
    live_cases = filter_cases_for_mode(raw_cases, "live")
    kb_dir = knowledge_dir or (Path(__file__).resolve().parents[1] / "data" / "knowledge")
    ingest_calls, ingest_tokens = _estimate_corpus_ingestion(settings, kb_dir)

    # Baseline: 1 opening turn + 1 turn per scripted phase_reply.
    baseline_calls = sum(1 + len(c.phase_replies) for c in live_cases)
    # Extraction probe: 1 call per declared turn prefix.
    probe_calls = sum(len(c.extraction_checks) for c in live_cases)
    # Agent: ~2 chat calls per turn (intake + optional tool selection / grounded answer).
    agent_chat_calls = sum(
        (1 + len(c.phase_replies)) * (3 if c.domain == "software" else 2) for c in live_cases
    )
    # Software cases embed query text up to 2 searches per case.
    agent_embed_calls = sum(2 for c in live_cases if c.domain == "software")
    total_calls = ingest_calls + baseline_calls + probe_calls + agent_chat_calls + agent_embed_calls

    if (
        settings.chat_input_rate is None
        or settings.chat_output_rate is None
        or settings.embedding_input_rate is None
    ):
        return LiveCostEstimate(
            split=split,
            live_case_count=len(live_cases),
            corpus_ingestion_calls=ingest_calls,
            corpus_ingestion_tokens=ingest_tokens,
            baseline_calls_estimate=baseline_calls,
            extraction_probe_calls=probe_calls,
            agent_chat_calls_estimate=agent_chat_calls,
            agent_embedding_calls_estimate=agent_embed_calls,
            total_calls_estimate=total_calls,
            worst_case_per_chat_call_usd=None,
            corpus_ingestion_cost_usd=None,
            realistic_cost_usd=None,
            upper_bound_cost_usd=None,
            recommended_daily_budget_usd=None,
            pricing_configured=False,
        )

    chat_rates = Rates(settings.chat_input_rate, settings.chat_output_rate)
    embed_rates = Rates(settings.embedding_input_rate, Decimal(0))

    worst_chat = chat_rates.cost(settings.model_input_tokens, settings.chat_output_tokens)
    worst_embed = embed_rates.cost(settings.model_input_tokens, 0)
    ingest_cost = embed_rates.cost(ingest_tokens, 0)
    # Realistic average: ~1200 input tokens, ~250 output tokens per chat call; ~100 tokens per query embed.
    realistic_chat = chat_rates.cost(1200, 250)
    realistic_embed = embed_rates.cost(100, 0)
    total_chat_calls = baseline_calls + probe_calls + agent_chat_calls

    realistic_total = (
        ingest_cost + realistic_chat * total_chat_calls + realistic_embed * agent_embed_calls
    ).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    upper_bound_total = (
        worst_chat * total_chat_calls + worst_embed * (ingest_calls + agent_embed_calls)
    ).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    # Recommended budget covers realistic total + 1 full worst-case reservation headroom, rounded up.
    recommended = max(
        (realistic_total * Decimal("2") + worst_chat).quantize(Decimal("0.01"), rounding=ROUND_CEILING),
        Decimal("0.10"),
    )

    return LiveCostEstimate(
        split=split,
        live_case_count=len(live_cases),
        corpus_ingestion_calls=ingest_calls,
        corpus_ingestion_tokens=ingest_tokens,
        baseline_calls_estimate=baseline_calls,
        extraction_probe_calls=probe_calls,
        agent_chat_calls_estimate=agent_chat_calls,
        agent_embedding_calls_estimate=agent_embed_calls,
        total_calls_estimate=total_calls,
        worst_case_per_chat_call_usd=format(worst_chat, "f"),
        corpus_ingestion_cost_usd=format(ingest_cost, "f"),
        realistic_cost_usd=format(realistic_total, "f"),
        upper_bound_cost_usd=format(upper_bound_total, "f"),
        recommended_daily_budget_usd=format(recommended, "f"),
        pricing_configured=True,
    )
