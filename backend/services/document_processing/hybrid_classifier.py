"""Deterministic hybrid classification fusion engine (Phase 7F.3).

Combines the unchanged Phase 7C deterministic rule classifier result with an optional
validated local VLM result from :class:`OllamaVLMAdapter`.

Invariants:
- Never silently replaces a strong rule prediction.
- Preserves BOTH original rule prediction and original VLM prediction.
- Never treats raw rule scores as probabilities or uncalibrated LLM output as probability.
- Routes conflicts, weak evidence, and unavailable-VLM ambiguities to NEEDS_REVIEW.
- Completely pure/deterministic and decoupled from DB, worker, and API layers.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.services.document_processing.page_classifier import (
    CLASSIFICATION_METHOD as RULE_CLASSIFICATION_METHOD,
    ClassifierConfig,
    PageDocumentCategory,
    classify_page,
)
from backend.services.document_processing.vlm_adapter import OllamaVLMAdapter
from backend.services.document_processing.vlm_schemas import VLMCallStatus, VLMInferenceResult

HYBRID_CLASSIFIER_VERSION = "hybrid-v1.0.0"
METHOD_RULES_ONLY = RULE_CLASSIFICATION_METHOD
METHOD_HYBRID = "hybrid_rules_vlm"
METHOD_FALLBACK_UNAVAILABLE = "rules_fallback_vlm_unavailable"
METHOD_FALLBACK_INVALID = "rules_fallback_vlm_invalid"

_NON_TARGET_LABELS = frozenset(
    {PageDocumentCategory.UNKNOWN.value, PageDocumentCategory.NEEDS_REVIEW.value}
)
_FALLBACK_UNAVAILABLE_STATUSES = frozenset(
    {
        VLMCallStatus.UNAVAILABLE,
        VLMCallStatus.MODEL_UNAVAILABLE,
        VLMCallStatus.TIMEOUT,
        VLMCallStatus.BUSY,
        VLMCallStatus.DISABLED,
    }
)


@dataclass(frozen=True)
class HybridFusionPolicy:
    """Explicit configurable decision policy for combining rule and VLM signals.

    Security note (Phase 7F.4):
    ``accept_vlm_on_rule_unknown`` defaults to ``False`` because prompt-level
    instructions and delimiters do not prevent prompt injection on small local
    VLMs. Setting ``accept_vlm_on_rule_unknown=True`` is EXPERIMENTAL ONLY and
    must NOT be used for production classification.
    """

    classifier_version: str = HYBRID_CLASSIFIER_VERSION
    escalate_on_unknown: bool = True
    escalate_on_needs_review: bool = True
    escalate_on_empty_page: bool = False
    never_override_strong_rule: bool = True
    accept_vlm_on_rule_unknown: bool = False
    min_vlm_evidence_items: int = 1
    resolve_rule_conflict_with_vlm: bool = False


def _rule_snapshot(rule_result: dict[str, Any]) -> dict[str, Any]:
    return {
        "predicted_category": rule_result.get("predicted_category"),
        "raw_score": rule_result.get("raw_score", 0.0),
        "score_is_calibrated": False,
        "runner_up_category": rule_result.get("runner_up_category"),
        "runner_up_score": rule_result.get("runner_up_score", 0.0),
        "review_status": rule_result.get("review_status"),
        "decision_reason": rule_result.get("decision_reason"),
        "classifier_version": rule_result.get("classifier_version"),
    }


def _safe_page_metadata(page: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(page, dict):
        return {}
    tables = page.get("tables") or []
    headers: list[str] = []
    for tbl in tables:
        if isinstance(tbl, dict):
            headers.extend(str(h) for h in (tbl.get("headers") or []) if str(h).strip())
    return {
        "page_number": page.get("page_number"),
        "orientation": page.get("orientation"),
        "page_width_pt": page.get("page_width_pt"),
        "page_height_pt": page.get("page_height_pt"),
        "rotation_deg": page.get("rotation_deg"),
        "char_count": page.get("char_count"),
        "image_coverage": page.get("image_coverage"),
        "vector_path_count": page.get("vector_path_count"),
        "table_count": len(tables),
        "table_headers": headers[:16],
        "extraction_method": page.get("extraction_method"),
    }


def _tag_evidence(
    rule_evidence: list[dict[str, Any]] | None,
    vlm_result: VLMInferenceResult | None,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for ev in rule_evidence or []:
        if isinstance(ev, dict):
            merged.append({**ev, "source_classifier": "rules"})
    if vlm_result is not None and vlm_result.ok and vlm_result.output is not None:
        for item in vlm_result.output.evidence:
            merged.append(
                {
                    "source_classifier": "vlm",
                    "model_name": vlm_result.model_name,
                    "category": vlm_result.output.predicted_category.value,
                    "signal_type": "vlm_evidence",
                    "excerpt": item,
                }
            )
    return merged


def should_escalate_to_vlm(
    rule_result: dict[str, Any],
    *,
    policy: HybridFusionPolicy | None = None,
) -> bool:
    """Return True if the Phase 7C rule decision should be escalated to the local VLM."""
    pol = policy or HybridFusionPolicy()
    pred = str(rule_result.get("predicted_category") or PageDocumentCategory.UNKNOWN.value)
    reason = str(rule_result.get("decision_reason") or "")

    if reason == "empty_page" and not pol.escalate_on_empty_page:
        return False
    if pred not in _NON_TARGET_LABELS and rule_result.get("review_status") == "auto":
        return not pol.never_override_strong_rule
    if pred == PageDocumentCategory.NEEDS_REVIEW.value:
        return pol.escalate_on_needs_review
    if pred == PageDocumentCategory.UNKNOWN.value:
        return pol.escalate_on_unknown
    return True


def fuse_classification_results(
    rule_result: dict[str, Any],
    vlm_result: VLMInferenceResult | None = None,
    *,
    page_metadata: dict[str, Any] | None = None,
    policy: HybridFusionPolicy | None = None,
    fallback_reason_override: str | None = None,
) -> dict[str, Any]:
    """Deterministically fuse a Phase 7C rule result and optional validated VLM result."""
    pol = policy or HybridFusionPolicy()
    pnum = int(rule_result.get("page_number") or 1)
    rule_cat = str(rule_result.get("predicted_category") or PageDocumentCategory.UNKNOWN.value)
    rule_runner = rule_result.get("runner_up_category")
    rule_rev = str(rule_result.get("review_status") or "needs_review")
    rule_reason = str(rule_result.get("decision_reason") or "rules_threshold_met")
    raw_score = float(rule_result.get("raw_score") or 0.0)
    rule_snap = _rule_snapshot(rule_result)
    vlm_snap = vlm_result.to_summary_dict() if vlm_result is not None else None
    merged_ev = _tag_evidence(rule_result.get("evidence"), vlm_result)

    def _emit(
        *,
        final_cat: str,
        method: str,
        review_status: str,
        decision_reason: str,
        runner_up: str | None = None,
        fallback_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "page_number": pnum,
            "predicted_category": final_cat,
            "final_category": final_cat,
            "raw_score": raw_score,
            "score_is_calibrated": False,
            "runner_up_category": runner_up,
            "evidence": merged_ev,
            "classifier_version": pol.classifier_version,
            "classification_method": method,
            "review_status": review_status,
            "decision_reason": decision_reason,
            "fallback_reason": fallback_reason,
            "rule_prediction": rule_snap,
            "vlm_prediction": vlm_snap,
            "page_metadata_summary": _safe_page_metadata(page_metadata),
        }

    # 1) No VLM result supplied -> preserve rule decision verbatim.
    if vlm_result is None:
        return _emit(
            final_cat=rule_cat,
            method=METHOD_FALLBACK_UNAVAILABLE if fallback_reason_override else METHOD_RULES_ONLY,
            review_status=rule_rev,
            decision_reason=rule_reason,
            runner_up=rule_runner,
            fallback_reason=fallback_reason_override,
        )

    # 2) Strong rule prediction is never silently replaced.
    if pol.never_override_strong_rule and rule_cat not in _NON_TARGET_LABELS and rule_rev == "auto":
        return _emit(
            final_cat=rule_cat,
            method=METHOD_RULES_ONLY,
            review_status="auto",
            decision_reason="strong_rule_preserved",
            runner_up=rule_runner,
        )

    # 3) VLM unavailable or returned invalid/malformed output -> rule-only fallback.
    if not vlm_result.ok or vlm_result.output is None:
        is_unavail = vlm_result.status in _FALLBACK_UNAVAILABLE_STATUSES
        return _emit(
            final_cat=rule_cat,
            method=METHOD_FALLBACK_UNAVAILABLE if is_unavail else METHOD_FALLBACK_INVALID,
            review_status=rule_rev,
            decision_reason=f"fallback_to_rules_{vlm_result.status.value}",
            runner_up=rule_runner,
            fallback_reason=vlm_result.error_code or vlm_result.status.value,
        )

    # 4) Validated VLM output exists -> deterministic fusion.
    vlm_cat = vlm_result.output.predicted_category.value
    vlm_needs_review = bool(vlm_result.output.needs_review)
    vlm_ev_count = len(vlm_result.output.evidence)

    # Case A: Rule abstained due to conflict (NEEDS_REVIEW).
    if rule_cat == PageDocumentCategory.NEEDS_REVIEW.value:
        if (
            pol.resolve_rule_conflict_with_vlm
            and not vlm_needs_review
            and vlm_ev_count >= pol.min_vlm_evidence_items
            and vlm_cat not in _NON_TARGET_LABELS
        ):
            return _emit(
                final_cat=vlm_cat,
                method=METHOD_HYBRID,
                review_status="auto",
                decision_reason="vlm_resolved_rule_conflict",
                runner_up=rule_runner,
            )
        return _emit(
            final_cat=PageDocumentCategory.NEEDS_REVIEW.value,
            method=METHOD_HYBRID,
            review_status="needs_review",
            decision_reason="rule_conflict_requires_human_review",
            runner_up=vlm_cat if vlm_cat not in _NON_TARGET_LABELS else rule_runner,
        )

    # Case B: Rule returned UNKNOWN (weak/sparse/single-signal).
    if rule_cat == PageDocumentCategory.UNKNOWN.value:
        if vlm_cat == PageDocumentCategory.UNKNOWN.value:
            return _emit(
                final_cat=PageDocumentCategory.UNKNOWN.value,
                method=METHOD_HYBRID,
                review_status="needs_review" if vlm_needs_review else rule_rev,
                decision_reason="rules_and_vlm_agree_unknown",
                runner_up=rule_runner,
            )
        if vlm_cat == PageDocumentCategory.NEEDS_REVIEW.value or vlm_needs_review:
            return _emit(
                final_cat=PageDocumentCategory.NEEDS_REVIEW.value,
                method=METHOD_HYBRID,
                review_status="needs_review",
                decision_reason="vlm_flagged_needs_review",
                runner_up=rule_runner,
            )
        if not pol.accept_vlm_on_rule_unknown:
            return _emit(
                final_cat=PageDocumentCategory.NEEDS_REVIEW.value,
                method=METHOD_HYBRID,
                review_status="needs_review",
                decision_reason="vlm_only_resolution_blocked_by_policy",
                runner_up=vlm_cat,
            )
        if vlm_ev_count >= pol.min_vlm_evidence_items:
            return _emit(
                final_cat=vlm_cat,
                method=METHOD_HYBRID,
                review_status="auto",
                decision_reason="vlm_resolved_rule_unknown",
                runner_up=rule_runner,
            )
        return _emit(
            final_cat=PageDocumentCategory.NEEDS_REVIEW.value,
            method=METHOD_HYBRID,
            review_status="needs_review",
            decision_reason="insufficient_vlm_evidence",
            runner_up=vlm_cat,
        )

    # Case C: Rule returned a concrete category (non-auto or override allowed).
    if vlm_cat == rule_cat:
        return _emit(
            final_cat=rule_cat,
            method=METHOD_HYBRID,
            review_status="needs_review" if vlm_needs_review else "auto",
            decision_reason="rules_and_vlm_agree",
            runner_up=rule_runner,
        )

    # Disagreement -> conservative NEEDS_REVIEW preserving both predictions.
    return _emit(
        final_cat=PageDocumentCategory.NEEDS_REVIEW.value,
        method=METHOD_HYBRID,
        review_status="needs_review",
        decision_reason="rules_and_vlm_disagree",
        runner_up=vlm_cat,
    )


def classify_page_hybrid(
    page: dict[str, Any],
    *,
    vlm_adapter: OllamaVLMAdapter | None = None,
    image_bytes: bytes | None = None,
    image_path: Path | None = None,
    rule_config: ClassifierConfig | None = None,
    fusion_policy: HybridFusionPolicy | None = None,
) -> dict[str, Any]:
    """Run Phase 7C rules first and escalate to the isolated local VLM only when policy allows."""
    pol = fusion_policy or HybridFusionPolicy()
    rule_result = classify_page(page, config=rule_config)
    page_meta = _safe_page_metadata(page)

    if not should_escalate_to_vlm(rule_result, policy=pol):
        return fuse_classification_results(
            rule_result,
            None,
            page_metadata=page_meta,
            policy=pol,
        )

    if vlm_adapter is None:
        return fuse_classification_results(
            rule_result,
            None,
            page_metadata=page_meta,
            policy=pol,
            fallback_reason_override="VLM_NOT_CONFIGURED",
        )

    vlm_result = vlm_adapter.classify(
        page.get("raw_text"),
        metadata=page_meta,
        image_bytes=image_bytes,
        image_path=image_path,
        rule_hint=rule_result,
    )
    return fuse_classification_results(
        rule_result,
        vlm_result,
        page_metadata=page_meta,
        policy=pol,
    )
