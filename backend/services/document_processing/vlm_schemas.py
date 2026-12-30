"""Strict Pydantic schemas and typed result contracts for local VLM classification (Phase 7F.3).

Validates untrusted structured JSON output returned by Ollama before any downstream
fusion logic may inspect it. Never trusts model-reported confidence as calibrated
probability (no ``confidence`` field is permitted).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator

from backend.services.document_processing.page_classifier import PageDocumentCategory

VLM_MAX_EVIDENCE_ITEMS = 5
VLM_MAX_EVIDENCE_LENGTH = 200
VLM_MAX_REASON_LENGTH = 300
VLM_ALLOWED_CATEGORIES: tuple[str, ...] = tuple(c.value for c in PageDocumentCategory)


class VLMCallStatus(str, Enum):
    SUCCESS = "success"
    UNAVAILABLE = "unavailable"
    MODEL_UNAVAILABLE = "model_unavailable"
    TIMEOUT = "timeout"
    INVALID_RESPONSE = "invalid_response"
    MALFORMED_OUTPUT = "malformed_output"
    TRUNCATED_OUTPUT = "truncated_output"
    MODEL_ERROR = "model_error"
    BUSY = "busy"
    DISABLED = "disabled"


class VLMOutputValidationError(ValueError):
    """Raised when model JSON content fails strict structural or policy validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class VLMClassificationOutput(BaseModel):
    """Validated structured output expected from the local VLM classifier."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    predicted_category: PageDocumentCategory
    evidence: list[str] = Field(..., max_length=VLM_MAX_EVIDENCE_ITEMS)
    reason: str = Field(..., min_length=1, max_length=VLM_MAX_REASON_LENGTH)
    needs_review: StrictBool

    @field_validator("evidence")
    @classmethod
    def _validate_evidence_items(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for idx, item in enumerate(value):
            if not isinstance(item, str):
                raise ValueError(f"evidence[{idx}] must be a string.")
            stripped = item.strip()
            if not stripped:
                raise ValueError(f"evidence[{idx}] must not be blank.")
            if len(stripped) > VLM_MAX_EVIDENCE_LENGTH:
                raise ValueError(
                    f"evidence[{idx}] exceeds max length of {VLM_MAX_EVIDENCE_LENGTH} characters."
                )
            cleaned.append(stripped)
        return cleaned


def ollama_json_schema() -> dict[str, Any]:
    """Return a strict JSON Schema dictionary compatible with Ollama's ``format`` parameter."""
    return {
        "type": "object",
        "properties": {
            "predicted_category": {
                "type": "string",
                "enum": list(VLM_ALLOWED_CATEGORIES),
            },
            "evidence": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": VLM_MAX_EVIDENCE_ITEMS,
            },
            "reason": {"type": "string"},
            "needs_review": {"type": "boolean"},
        },
        "required": ["predicted_category", "evidence", "reason", "needs_review"],
        "additionalProperties": False,
    }


def validate_vlm_json_content(
    raw_content: Any,
    *,
    done_reason: str | None = None,
) -> VLMClassificationOutput:
    """Strictly parse and validate raw text content returned by Ollama.

    Rejects empty, truncated, malformed, non-object, extra-field, invalid-category,
    or oversized-evidence outputs.
    """
    if done_reason == "length":
        raise VLMOutputValidationError(
            "TRUNCATED_OUTPUT",
            "Model output hit token limit and may be truncated.",
        )
    if not isinstance(raw_content, str):
        raise VLMOutputValidationError(
            "MALFORMED_OUTPUT",
            "Model message content is not a string.",
        )
    stripped = raw_content.strip()
    if not stripped:
        raise VLMOutputValidationError("EMPTY_OUTPUT", "Model returned empty output.")

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        code = (
            "TRUNCATED_OUTPUT"
            if (stripped.startswith("{") and not stripped.endswith("}"))
            else "MALFORMED_OUTPUT"
        )
        raise VLMOutputValidationError(code, f"Invalid JSON output: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise VLMOutputValidationError(
            "SCHEMA_VALIDATION_FAILED",
            "Model JSON output must be an object.",
        )

    try:
        return VLMClassificationOutput.model_validate(parsed)
    except ValidationError as exc:
        raise VLMOutputValidationError(
            "SCHEMA_VALIDATION_FAILED",
            f"Schema validation failed ({exc.error_count()} error(s)).",
        ) from exc


@dataclass(frozen=True)
class VLMInferenceResult:
    """Typed, sanitized result returned by :class:`OllamaVLMAdapter`."""

    ok: bool
    status: VLMCallStatus
    output: VLMClassificationOutput | None = None
    error_code: str | None = None
    error_message: str | None = None
    model_name: str = ""
    prompt_version: str = ""
    used_image: bool = False
    duration_seconds: float = 0.0
    load_seconds: float | None = None
    prompt_tokens: int | None = None
    eval_tokens: int | None = None
    tokens_per_sec: float | None = None
    score_is_calibrated: bool = False

    def to_summary_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot preserving provenance without raw prompts/images."""
        return {
            "ok": self.ok,
            "status": self.status.value,
            "predicted_category": self.output.predicted_category.value if self.output else None,
            "evidence": list(self.output.evidence) if self.output else [],
            "reason": self.output.reason if self.output else None,
            "needs_review": self.output.needs_review if self.output else None,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "model_name": self.model_name,
            "prompt_version": self.prompt_version,
            "used_image": self.used_image,
            "duration_seconds": self.duration_seconds,
            "load_seconds": self.load_seconds,
            "prompt_tokens": self.prompt_tokens,
            "eval_tokens": self.eval_tokens,
            "tokens_per_sec": self.tokens_per_sec,
            "score_is_calibrated": False,
        }
