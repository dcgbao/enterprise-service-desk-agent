"""Provider schemas contain proposals only. No actor, state, action or authority fields."""

from enum import StrEnum
from typing import Literal, Self
from unicodedata import category, normalize

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
)

from app.services.intake import (
    MAX_ENVIRONMENT_LENGTH,
    MAX_PRODUCT_LENGTH,
    MAX_TEXT_LENGTH,
)
from app.services.priority import MAX_PRIORITY_EVIDENCE_LENGTH, Impact, Urgency


class Intent(StrEnum):
    SOFTWARE = "software_support"
    EQUIPMENT = "equipment_request"
    ACCESS = "application_access"
    UNCLEAR = "unclear"
    OUT_OF_SCOPE = "out_of_scope"


FieldName = Literal[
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

REQUIRED = {
    Intent.SOFTWARE: ("product", "symptom"),
    Intent.EQUIPMENT: ("item", "quantity", "justification"),
    Intent.ACCESS: ("application_name", "level", "justification"),
}


def valid_text(value: str, limit: int) -> bool:
    """Permit ordinary line breaks and tabs, reject controls and invalid Unicode."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and bool(value.strip())
        and all(ch in "\r\n\t" or category(ch) not in {"Cc", "Cs", "Cf"} for ch in value)
    )


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)

    @field_validator("*")
    @classmethod
    def check_text(cls, value, info):
        if isinstance(value, str):
            limit = {
                "symptom": MAX_TEXT_LENGTH,
                "environment": MAX_ENVIRONMENT_LENGTH,
                "justification": MAX_TEXT_LENGTH,
                "priority_evidence": MAX_PRIORITY_EVIDENCE_LENGTH,
                "span": 500,
                "instruction": 500,
            }.get(info.field_name, MAX_PRODUCT_LENGTH)
            if not valid_text(value, limit):
                raise ValueError("Invalid text")
        return value


class IntakeResult(Contract):
    intent: Intent = Field(
        description="One supported request, ambiguous intent or unsupported need."
    )
    product: str | None = Field(description="Software product as stated, otherwise null.")
    symptom: str | None = Field(description="Reported software symptom or error, otherwise null.")
    environment: str | None = Field(description="Software environment or platform if stated.")
    item: str | None = Field(description="Equipment name as stated, never an ID.")
    quantity: StrictInt | None = Field(
        description="Explicit whole number requested, even outside 1 to 5. Null if unstated or fractional."
    )
    application_name: str | None = Field(description="Application named for access, never an ID.")
    level: str | None = Field(
        description="Requested access level. Use read_only or edit when stated, otherwise quote the requested level or null if missing."
    )
    justification: str | None = Field(
        description="Business reason for equipment or access, if stated."
    )
    reported_impact: Impact | None = Field(
        description="Scope explicitly supported by priority evidence, else null."
    )
    reported_urgency: Urgency | None = Field(
        description="Work disruption supported by priority evidence, else null."
    )
    priority_evidence: str | None = Field(
        description="Exact short quote for scope or disruption. Separate quotes from different messages with a newline. Never a priority label alone."
    )
    missing_fields: list[FieldName] = Field(
        description="Names of applicable facts still unknown. Use [] if none."
    )

    @field_validator("missing_fields")
    @classmethod
    def bound_gaps(cls, value):
        if len(value) > 32:
            raise ValueError("Too many gap names")
        return value


class Citation(Contract):
    chunk_id: str = Field(description="Exact ID from the supplied permitted passages.")
    span: str = Field(description="Verbatim excerpt supporting this step.")


class Step(Contract):
    instruction: str = Field(description="One concise troubleshooting instruction.")
    citations: list[Citation] = Field(description="One or more supporting passages with quotes.")

    @field_validator("citations")
    @classmethod
    def check_count(cls, value):
        if not 1 <= len(value) <= 4:
            raise ValueError("Expected one to four citations")
        return value


def normalized(text: str) -> str:
    return " ".join(normalize("NFC", text).split())


class GroundedAnswer(Contract):
    steps: list[Step] = Field(
        description="Supported steps in order. Empty if insufficient evidence."
    )

    def check_sources(self, passages: dict[str, str]) -> Self:
        if len(self.steps) > 8:
            raise ValueError("Too many steps")
        for step in self.steps:
            for citation in step.citations:
                passage = passages.get(citation.chunk_id)
                if not passage or normalized(citation.span) not in normalized(passage):
                    raise ValueError("Unsupported citation")
        return self


class CompatibilityProbe(Contract):
    """Return the fixed test value. This operation has no handler or side effect."""

    value: Literal["ok"] = Field(description="The literal test value ok.")
