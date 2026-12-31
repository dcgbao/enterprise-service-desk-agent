"""Turn grounded proposals into advisory facts without writing any business record."""

import re
from dataclasses import dataclass, field
from math import inf
from uuid import UUID

from sqlalchemy import Engine, select

from app.ai.contracts import REQUIRED, IntakeResult, Intent, normalized
from app.ai.limits import bound_statement
from app.ai.prompts import RequesterText
from app.db.models import AccessRule, Application, EquipmentItem
from app.services.authorization import department_access
from app.services.intake import VALID_ACCESS_LEVELS, InvalidInput, validate_quantity
from app.services.priority import (
    MAX_PRIORITY_EVIDENCE_LENGTH,
    PriorityPreview,
    preview_priority,
)


@dataclass(frozen=True)
class Span:
    turn_id: UUID
    start: int
    end: int


@dataclass(frozen=True)
class IntakeProposal:
    parsed: IntakeResult = field(repr=False)  # For restricted pre-enrichment evaluation.
    facts: dict = field(repr=False)
    spans: dict[str, Span]
    missing_fields: tuple[str, ...]
    priority: PriorityPreview = field(repr=False)

    @property
    def evidence_spans(self) -> tuple[Span, ...]:
        """One original span per distinct excerpt, in priority_evidence order."""
        return tuple(
            dict.fromkeys(
                self.spans[k] for k in ("reported_impact", "reported_urgency") if k in self.spans
            )
        )


def _forms(label: str, equipment: bool) -> set[str]:
    """Conservative regular inflections for equipment. Application names are identifiers."""
    name = normalized(label).casefold()
    forms = {name}
    if equipment:
        if name.endswith("ies"):
            forms.add(name[:-3] + "y")
        elif name.endswith(("ches", "shes", "xes", "sses")):
            forms.add(name[:-2])
        elif name.endswith("s") and not name.endswith(("ss", "us", "is")):
            forms.add(name[:-1])
        elif re.search(r"[^aeiou]y$", name):
            forms.add(name[:-1] + "ies")
        elif name.endswith(("ch", "sh", "x", "ss")):
            forms.add(name + "es")
        else:
            forms.add(name + "s")
    return forms - {""}


def _catalog_span(name, value, sources):
    # Match canonical Unicode and collapsed whitespace while retaining original offsets.
    labels = _forms(value, name == "item")
    for source in reversed(sources):
        words = list(re.finditer(r"\S+", source.text))
        width = len(normalized(value).split())
        for idx in range(len(words) - width + 1):
            start, end = words[idx].start(), words[idx + width - 1].end()
            raw = source.text[start:end]
            candidate = raw.strip(".,!?;:()[]{}'\"“”‘’")
            for text in (raw, candidate):
                if normalized(text).casefold() in labels:
                    offset = start + raw.index(text)
                    return Span(source.turn_id, offset, offset + len(text))
    return None


def _locate(name: str, value, sources: tuple[RequesterText, ...]) -> Span | None:
    if name in {"item", "application_name"}:
        return _catalog_span(name, value, sources)
    if name == "quantity":
        try:
            validate_quantity(value)
        except InvalidInput:
            return None
        word = ("", "one", "two", "three", "four", "five")[value]
        pattern = rf"(?<![\w.+-])(?:{value}|{word})(?!\w|[.,]\d)"
    elif name == "level":
        if value not in VALID_ACCESS_LEVELS:
            return None
        pattern = r"\bread[_ -]only\b" if value == "read_only" else r"\bedit\b"
    else:
        pattern = re.escape(value)
        if name == "product":
            pattern = rf"(?<!\w){pattern}(?!\w)"
    for source in reversed(sources):
        match = re.search(
            pattern, source.text, re.IGNORECASE if name in {"level", "quantity"} else 0
        )
        if match:
            return Span(source.turn_id, match.start(), match.end())
    return None


_CUES = {
    "individual": r"\b(?:i|me|myself|individual|only me)\b",
    "team": r"\bteam\b",
    "organization": (
        r"\b(?:everyone(?! (?:in|on) (?:my|our|the) team)|all (?:employees|staff|users)"
        r"|(?:organization|company)[ -]wide|(?:entire|whole) (?:organization|company)"
        r"|(?:organization|company)(?= is (?:blocked|affected)))\b"
    ),
    "blocked": r"\b(?:blocked|(?:can\s*not|can['’]t|unable to)\s+(?:work|access|use|join|connect|log in|sign in|proceed|continue|complete))\b",
    "degraded": r"\b(?:degraded|slow|slower|intermittent|impaired)\b",
    "routine": r"\b(?:routine|no disruption|not urgent)\b",
}
_NEGATION = re.compile(
    r"\b(?:not|never|no longer|isn['’]t|aren['’]t|wasn['’]t|weren['’]t)"
    r"(?:\s+(?:the|our|my|at all|actually|currently|completely|entirely|really))?\s*$",
    re.IGNORECASE,
)


def _supported_span(value, sources, quotes):
    """Check each proposed dimension separately, including context omitted by the quote."""
    if value is None:
        return None
    for source in reversed(sources):
        for match in reversed(list(re.finditer(_CUES[value], source.text, re.IGNORECASE))):
            if _NEGATION.search(source.text[: match.start()]):
                return None  # A later correction supersedes older evidence.
            for quote in quotes:
                start = source.text.rfind(quote, 0, match.start() + len(quote))
                if start >= 0 and start <= match.start() and start + len(quote) >= match.end():
                    return Span(source.turn_id, start, start + len(quote))
            # A different turn can supply the other dimension. Keep the original clause.
            if not any(q in source.text for q in quotes):
                start = max(source.text.rfind(c, 0, match.start()) for c in ".!?\n") + 1
                end = re.search(r"[.!?\n]", source.text[match.end() :])
                stop = match.end() + end.start() if end else len(source.text)
                excerpt = source.text[start:stop].strip()
                if len(excerpt) <= MAX_PRIORITY_EVIDENCE_LENGTH:
                    start = source.text.index(excerpt, start)
                    return Span(source.turn_id, start, start + len(excerpt))
    return None


def _priority(parsed, sources, facts, spans):
    if parsed.intent not in REQUIRED or not parsed.priority_evidence:
        return preview_priority(None, None, None)
    quotes = [q.strip() for q in parsed.priority_evidence.splitlines() if q.strip()]
    texts = {source.turn_id: source.text for source in sources}
    quotes = [q for q in quotes if any(q in text for text in texts.values())]
    if not quotes:
        return preview_priority(None, None, None)
    support = {}
    for name in ("reported_impact", "reported_urgency"):
        span = _supported_span(getattr(parsed, name), sources, quotes)
        if span:
            support[name] = span
    excerpts = {span: texts[span.turn_id][span.start : span.end] for span in support.values()}
    if not any(text in quotes for text in excerpts.values()):
        return preview_priority(None, None, None)
    evidence = "\n".join(excerpts.values())
    if len(evidence) > MAX_PRIORITY_EVIDENCE_LENGTH:
        return preview_priority(None, None, None)
    priority = preview_priority(
        parsed.reported_impact if "reported_impact" in support else None,
        parsed.reported_urgency if "reported_urgency" in support else None,
        evidence,
    )
    if priority.priority_evidence:
        facts["priority_evidence"] = priority.priority_evidence
        spans.update(support)
        if len(excerpts) == 1:
            spans["priority_evidence"] = next(iter(excerpts))
        for name in support:
            facts[name] = getattr(priority, name).value
    return priority


def _catalog(engine, department, equipment, facts, spans, deadline):
    name = "item" if equipment else "application_name"
    key = "item_id" if equipment else "app_id"
    catalog = EquipmentItem if equipment else Application
    column = EquipmentItem.normalized_name if equipment else Application.name
    if name in facts:
        labels = _forms(facts[name], equipment)
        with engine.connect() as db:
            bound_statement(db, deadline)
            matches = [
                (ref, title)
                for ref, title in db.execute(select(catalog.id, column).where(catalog.active))
                if labels & _forms(title, equipment)
            ]
            if len(matches) == 1:
                ref, title = matches[0]
                facts[key] = str(ref)
                facts[name] = title
                if "level" not in facts:
                    return
                bound_statement(db, deadline)
                if db.scalar(
                    select(AccessRule.app_id).where(
                        AccessRule.app_id == ref,
                        AccessRule.level == facts["level"],
                        department_access(department),
                    )
                ):
                    return
            else:
                facts.pop(name)
                spans.pop(name)
    facts.pop("level", None)
    spans.pop("level", None)


def validate_intake(
    engine: Engine,
    department: str,
    parsed: IntakeResult,
    sources: tuple[RequesterText, ...],
    *,
    deadline: float = inf,
    prior_application: str | None = None,
) -> IntakeProposal:
    facts = {}
    spans = {}
    required = REQUIRED.get(parsed.intent, ())
    applicable = (*required, "environment") if parsed.intent == Intent.SOFTWARE else required
    for name in applicable:
        value = getattr(parsed, name)
        if value is not None and (span := _locate(name, value, sources)):
            facts[name] = value
            spans[name] = span
    # Check a level-only follow-up against the earlier application and its source span.
    # Keep the parsed extraction unchanged for evaluation.
    if (
        parsed.intent == Intent.ACCESS
        and parsed.application_name is None
        and "level" in facts
        and prior_application
        and (span := _locate("application_name", prior_application, sources))
    ):
        facts["application_name"] = prior_application
        spans["application_name"] = span
    priority = _priority(parsed, sources, facts, spans)
    if parsed.intent in {Intent.EQUIPMENT, Intent.ACCESS}:
        _catalog(engine, department, parsed.intent == Intent.EQUIPMENT, facts, spans, deadline)
    gaps = [name for name in required if name not in facts]
    if parsed.intent in REQUIRED:
        gaps.extend(name for name in ("reported_impact", "reported_urgency") if name not in facts)
    return IntakeProposal(parsed, facts, spans, tuple(gaps), priority)
