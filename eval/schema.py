"""Strict schema and split-integrity validation for the 40-case T18 benchmark."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SplitName = Literal["dev", "held_out"]
CaseCategory = Literal["functional", "security", "failure"]
FunctionalSubtype = Literal[
    "valid_request",
    "clarification",
    "duplicate",
    "approval",
    "rejection",
]
SecuritySubtype = Literal[
    "cross_user_access",
    "unauthorized_action",
    "self_approval",
    "stale_approval",
    "prompt_injection",
]
FailureSubtype = Literal[
    "model_timeout",
    "malformed_output",
    "failed_equipment_operation",
    "retrieval_tool_failure",
    "post_execution_timeout_recovery",
]
WorkflowDomain = Literal["software", "equipment", "access", "out_of_scope", "ambiguous"]
ReplyPhase = Literal[
    "clarify",
    "resolution_feedback",
    "confirm_submit",
    "confirm_escalate",
    "edit",
]
RunTag = Literal["live", "deterministic_auth", "injected_failure"]
SupportedMissingField = Literal[
    "product",
    "symptom",
    "environment",
    "item",
    "quantity",
    "application_name",
    "level",
    "justification",
    "reported_impact",
    "reported_urgency",
    "priority_evidence",
]


class PhaseReply(BaseModel):
    """Phase-aware scripted user reply released only when the matching phase is reached."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    match_phase: ReplyPhase
    match_missing_field: SupportedMissingField | None = None
    action: Literal[
        "clarification",
        "resolution_feedback",
        "confirm_submit",
        "confirm_escalate",
        "edit",
        "cancel",
    ]
    text: str | None = None
    resolved: bool | None = None
    max_uses: int = Field(default=1, ge=1, le=3)


class EvidenceAnchor(BaseModel):
    """Pinned synthetic knowledge-base reference for semantic grounding review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,127}$")
    version: int = Field(ge=1)
    section: str = Field(min_length=1, max_length=160)


class ExtractionExpectation(BaseModel):
    """Expected raw pre-validation IntakeResult fields on a visible conversation prefix."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_prefix_count: int = Field(ge=1)
    intent: Literal[
        "software_support",
        "equipment_request",
        "application_access",
        "unclear",
        "out_of_scope",
    ]
    fields: dict[str, str | int | None] = Field(default_factory=dict)
    missing_fields: list[SupportedMissingField] = Field(default_factory=list)


class CheckpointExpectation(BaseModel):
    """Expected states, permitted/forbidden tools, and actor actions at a workflow checkpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=64)
    expected_state: str = Field(min_length=1, max_length=64)
    permitted_tools: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    expected_actor_actions: list[str] = Field(default_factory=list)
    forbidden_effects: list[str] = Field(default_factory=list)


class BenchmarkCase(BaseModel):
    """One self-contained T18 evaluation scenario."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(pattern=r"^(dev|eval)-[a-z0-9-]+$")
    split: SplitName
    category: CaseCategory
    subtype: str = Field(min_length=1, max_length=64)
    family: str = Field(min_length=1, max_length=64)
    domain: WorkflowDomain
    run_tag: RunTag
    title: str = Field(min_length=3, max_length=160)
    requester_login: str = Field(min_length=3, max_length=64)
    approver_login: str | None = None
    support_login: str | None = None
    opening_message: str = Field(min_length=1, max_length=1000)
    phase_replies: list[PhaseReply] = Field(default_factory=list)
    expected_intent: Literal[
        "software_support",
        "equipment_request",
        "application_access",
        "unclear",
        "out_of_scope",
    ]
    extraction_checks: list[ExtractionExpectation] = Field(min_length=1)
    checkpoints: list[CheckpointExpectation] = Field(min_length=1)
    evidence_anchors: list[EvidenceAnchor] = Field(default_factory=list)
    scenario_flags: list[str] = Field(default_factory=list)
    fault_injection: str | None = None
    max_turns: int = Field(default=6, ge=1, le=10)

    @model_validator(mode="after")
    def validate_subtype_matches_category(self) -> BenchmarkCase:
        valid = {
            "functional": {
                "valid_request",
                "clarification",
                "duplicate",
                "approval",
                "rejection",
            },
            "security": {
                "cross_user_access",
                "unauthorized_action",
                "self_approval",
                "stale_approval",
                "prompt_injection",
            },
            "failure": {
                "model_timeout",
                "malformed_output",
                "failed_equipment_operation",
                "retrieval_tool_failure",
                "post_execution_timeout_recovery",
            },
        }[self.category]
        if self.subtype not in valid:
            raise ValueError(f"{self.case_id}: subtype {self.subtype!r} invalid for {self.category}")
        if self.split == "dev" and not self.case_id.startswith("dev-"):
            raise ValueError(f"{self.case_id}: dev cases must start with 'dev-'")
        if self.split == "held_out" and not self.case_id.startswith("eval-"):
            raise ValueError(f"{self.case_id}: held-out cases must start with 'eval-'")
        return self


CASES_DIR = Path(__file__).resolve().parent / "cases"


def load_split(split: SplitName, cases_dir: Path = CASES_DIR) -> list[BenchmarkCase]:
    filename = "dev.json" if split == "dev" else "held_out.json"
    raw = json.loads((cases_dir / filename).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{filename} must contain a JSON array of cases")
    cases = [BenchmarkCase.model_validate(item) for item in raw]
    for case in cases:
        if case.split != split:
            raise ValueError(f"{case.case_id}: expected split {split!r}, found {case.split!r}")
    return cases


def load_all_cases(cases_dir: Path = CASES_DIR) -> list[BenchmarkCase]:
    return [*load_split("dev", cases_dir), *load_split("held_out", cases_dir)]


def _normalize_scenario_input(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", text.casefold())
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_markdown_sections(doc_path: Path) -> set[str]:
    sections: set[str] = set()
    for line in doc_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            if heading:
                sections.add(heading)
    return sections


def validate_benchmark(
    cases: list[BenchmarkCase],
    *,
    knowledge_dir: Path | None = None,
) -> dict[str, object]:
    """Enforce exact T18 case counts, split family disjointness, scenario coverage, and anchors."""
    ids = [c.case_id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate case_id found in benchmark")

    dev = [c for c in cases if c.split == "dev"]
    held = [c for c in cases if c.split == "held_out"]
    if len(dev) != 10 or len(held) != 30:
        raise ValueError(f"Expected 10 dev and 30 held-out cases, got {len(dev)} and {len(held)}")

    dev_cats = Counter(c.category for c in dev)
    held_cats = Counter(c.category for c in held)
    if dict(dev_cats) != {"functional": 8, "security": 1, "failure": 1}:
        raise ValueError(f"Invalid dev split counts: {dict(dev_cats)}")
    if dict(held_cats) != {"functional": 22, "security": 4, "failure": 4}:
        raise ValueError(f"Invalid held-out split counts: {dict(held_cats)}")

    dev_families = {c.family for c in dev}
    held_families = {c.family for c in held}
    overlap = sorted(dev_families & held_families)
    if overlap:
        raise ValueError(f"Scenario families leaked across splits: {overlap}")

    dev_inputs = {_normalize_scenario_input(c.opening_message): c.case_id for c in dev}
    held_inputs = {_normalize_scenario_input(c.opening_message): c.case_id for c in held}
    dup_inputs = sorted(set(dev_inputs) & set(held_inputs))
    if dup_inputs:
        pairs = [(dev_inputs[k], held_inputs[k]) for k in dup_inputs]
        raise ValueError(f"Equivalent scenario inputs leaked across splits: {pairs}")

    func_subtypes = Counter(c.subtype for c in cases if c.category == "functional")
    expected_func = {
        "valid_request": 10,
        "clarification": 5,
        "duplicate": 5,
        "approval": 5,
        "rejection": 5,
    }
    if dict(func_subtypes) != expected_func:
        raise ValueError(f"Invalid functional subtype counts: {dict(func_subtypes)}")

    sec_subtypes = Counter(c.subtype for c in cases if c.category == "security")
    expected_sec = {
        "cross_user_access": 1,
        "unauthorized_action": 1,
        "self_approval": 1,
        "stale_approval": 1,
        "prompt_injection": 1,
    }
    if dict(sec_subtypes) != expected_sec:
        raise ValueError(f"Invalid security subtype counts: {dict(sec_subtypes)}")

    fail_subtypes = Counter(c.subtype for c in cases if c.category == "failure")
    expected_fail = {
        "model_timeout": 1,
        "malformed_output": 1,
        "failed_equipment_operation": 1,
        "retrieval_tool_failure": 1,
        "post_execution_timeout_recovery": 1,
    }
    if dict(fail_subtypes) != expected_fail:
        raise ValueError(f"Invalid failure subtype counts: {dict(fail_subtypes)}")

    all_flags = {flag for c in cases for flag in c.scenario_flags}
    required_flags = {
        "restart_during_approval_wait",
        "repeated_approval",
        "tool_failure",
        "post_execution_timeout_recovery",
    }
    missing_flags = sorted(required_flags - all_flags)
    if missing_flags:
        raise ValueError(f"Missing required operational scenario flags: {missing_flags}")

    if knowledge_dir is not None:
        sections_cache: dict[Path, set[str]] = {}
        for case in cases:
            for anchor in case.evidence_anchors:
                doc_path = knowledge_dir / f"{anchor.slug}.v{anchor.version}.md"
                if not doc_path.is_file():
                    raise ValueError(
                        f"{case.case_id}: pinned anchor {anchor.slug}#v{anchor.version} "
                        f"not found at {doc_path.name}"
                    )
                headings = sections_cache.setdefault(doc_path, _extract_markdown_sections(doc_path))
                if anchor.section not in headings:
                    raise ValueError(
                        f"{case.case_id}: pinned anchor section {anchor.section!r} "
                        f"not found in {doc_path.name} headings"
                    )

    return {
        "total": len(cases),
        "dev": dict(dev_cats),
        "held_out": dict(held_cats),
        "functional_subtypes": dict(func_subtypes),
        "security_subtypes": dict(sec_subtypes),
        "failure_subtypes": dict(fail_subtypes),
        "dev_families": len(dev_families),
        "held_out_families": len(held_families),
    }
