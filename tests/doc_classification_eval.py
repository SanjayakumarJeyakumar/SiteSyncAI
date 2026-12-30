"""Reproducible evaluation harness for Phase 7C deterministic and Phase 7F hybrid classifiers.

Pure Python standard library — evaluates the UNCHANGED Phase 7C ``classify_page()`` and
Phase 7F.3/7F.4 safe ``classify_page_hybrid()`` (preserving ``accept_vlm_on_rule_unknown=False``).

Enforces:
- Document-ID-grouped splitting (zero page leakage across dev / val / test).
- Duplicate document detection by SHA-256 content hash (reports only; never deletes).
- Anti-contamination guard refusing synthetic or unreviewed pages unless
  ``allow_synthetic=True`` is explicitly passed for software testing.
- Strict separation between abstention (NEEDS_REVIEW), UNKNOWN predictions, and
  wrong-class automatic predictions.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import random
from typing import Any, Callable

from backend.services.document_processing.hybrid_classifier import (
    HybridFusionPolicy,
    classify_page_hybrid,
)
from backend.services.document_processing.page_classifier import (
    CLASSIFIER_VERSION,
    TARGET_CATEGORIES,
    ClassifierConfig,
    classify_page,
)

GROUND_TRUTH_LABELS: tuple[str, ...] = tuple(c.value for c in TARGET_CATEGORIES) + ("UNKNOWN",)
PREDICTED_LABELS: tuple[str, ...] = GROUND_TRUTH_LABELS + ("NEEDS_REVIEW",)
GENUINE_ORIGINS = frozenset({"genuine_digital", "genuine_scan"})


def validate_page_annotation(record: dict[str, Any]) -> list[str]:
    """Validate one per-page annotation record against the Phase 7E/7F.5 schema rules."""
    errors: list[str] = []
    for req in (
        "dataset_version",
        "document_id",
        "page_number",
        "origin",
        "true_category",
        "review_status",
        "annotation_notes",
    ):
        if req not in record or record[req] is None:
            errors.append(f"Missing required field: {req}")
    doc_id = record.get("document_id")
    if not isinstance(doc_id, str) or not doc_id.strip():
        errors.append("document_id must be a non-empty string.")
    if record.get("origin") not in ("genuine_digital", "genuine_scan", "synthetic"):
        errors.append(f"Invalid origin: {record.get('origin')!r}")
    if record.get("true_category") not in GROUND_TRUTH_LABELS:
        errors.append(
            f"Invalid true_category: {record.get('true_category')!r} "
            "(NEEDS_REVIEW is not a valid ground-truth label)."
        )
    if record.get("review_status") not in ("draft", "reviewed", "ambiguous"):
        errors.append(f"Invalid review_status: {record.get('review_status')!r}")
    pnum = record.get("page_number")
    if not isinstance(pnum, int) or isinstance(pnum, bool) or pnum < 1:
        errors.append(f"Invalid page_number: {pnum!r}")
    return errors


def detect_duplicate_document_hashes(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Report suspected duplicate documents sharing the same SHA-256 content hash.

    Read-only diagnostic: never deletes, merges, or overwrites any files or records.
    """
    by_hash: dict[str, list[str]] = defaultdict(list)
    for doc in documents:
        if not isinstance(doc, dict):
            continue
        sha = str(doc.get("sha256") or "").strip().lower()
        doc_id = str(doc.get("document_id") or "").strip()
        if sha and doc_id:
            by_hash[sha].append(doc_id)
    return [
        {"sha256": sha, "document_ids": sorted(set(ids))}
        for sha, ids in sorted(by_hash.items())
        if len(set(ids)) > 1
    ]


def split_by_document_id(
    document_ids: list[str],
    *,
    dev_ratio: float = 0.6,
    val_ratio: float = 0.2,
    test_ratio: float = 0.2,
    seed: int = 42,
) -> dict[str, list[str]]:
    """Deterministically assign unique document IDs to dev/val/test with zero overlap.

    Rejects missing/blank or duplicate document IDs.
    """
    if abs((dev_ratio + val_ratio + test_ratio) - 1.0) > 1e-6:
        raise ValueError("Split ratios must sum to 1.0.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw_id in document_ids:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError(f"Missing or blank document_id: {raw_id!r}")
        did = raw_id.strip()
        if did in seen:
            raise ValueError(f"Duplicate document_id in split input: {did!r}")
        seen.add(did)
        cleaned.append(did)

    unique_ids = sorted(cleaned)
    rng = random.Random(seed)
    rng.shuffle(unique_ids)

    n = len(unique_ids)
    n_dev = int(round(n * dev_ratio))
    n_val = int(round(n * val_ratio))
    if n_dev + n_val > n:
        n_val = max(0, n - n_dev)

    dev = sorted(unique_ids[:n_dev])
    val = sorted(unique_ids[n_dev : n_dev + n_val])
    test = sorted(unique_ids[n_dev + n_val :])
    return {"dev": dev, "val": val, "test": test}


def verify_no_split_leakage(splits: dict[str, list[str]]) -> None:
    """Raise ValueError if any document_id is blank, duplicated, or spans multiple splits."""
    seen: dict[str, str] = {}
    for split_name, doc_ids in splits.items():
        local_seen: set[str] = set()
        for raw_id in doc_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError(f"Missing or blank document_id in split {split_name!r}.")
            doc_id = raw_id.strip()
            if doc_id in local_seen:
                raise ValueError(f"Duplicate document_id={doc_id!r} inside split {split_name!r}.")
            local_seen.add(doc_id)
            if doc_id in seen and seen[doc_id] != split_name:
                raise ValueError(
                    f"Data leakage detected: document_id={doc_id!r} appears in both "
                    f"{seen[doc_id]!r} and {split_name!r}."
                )
            seen[doc_id] = split_name


def _score_predictions(
    annotations: list[dict[str, Any]],
    predict_fn: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    experiment_name: str,
    classifier_version: str,
    allow_synthetic: bool,
    is_experimental_diagnostic: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not annotations:
        raise ValueError("Cannot evaluate an empty annotation set.")

    seen_keys: set[tuple[str, int]] = set()
    origin_counts: Counter[str] = Counter()
    pages_per_cat: Counter[str] = Counter()
    docs_per_cat: dict[str, set[str]] = defaultdict(set)
    vlm_status_counts: Counter[str] = Counter()
    method_counts: Counter[str] = Counter()
    ambiguous_count = 0

    confusion: dict[str, dict[str, int]] = {
        true_lbl: {pred_lbl: 0 for pred_lbl in PREDICTED_LABELS}
        for true_lbl in GROUND_TRUTH_LABELS
    }

    misclassified: list[dict[str, Any]] = []
    abstained: list[dict[str, Any]] = []
    ocr_noise_failures: list[dict[str, Any]] = []
    sparse_drawing_failures: list[dict[str, Any]] = []
    confused_pairs: Counter[tuple[str, str]] = Counter()

    correct_auto = 0
    incorrect_auto = 0
    correct_abstentions = 0
    incorrect_abstentions = 0
    unknown_pred_count = 0

    for ann in annotations:
        errs = validate_page_annotation(ann)
        if errs:
            raise ValueError(f"Invalid annotation {ann.get('document_id')}#p{ann.get('page_number')}: {errs}")

        origin = ann["origin"]
        if not allow_synthetic and origin not in GENUINE_ORIGINS:
            raise ValueError(
                f"Refusing non-genuine origin {origin!r} without allow_synthetic=True."
            )
        if ann["review_status"] == "ambiguous":
            ambiguous_count += 1
        if not allow_synthetic and ann["review_status"] != "reviewed":
            raise ValueError(
                f"Refusing unreviewed annotation {ann['document_id']}#p{ann['page_number']} "
                f"(status={ann['review_status']!r})."
            )

        doc_id = str(ann["document_id"]).strip()
        pnum = int(ann["page_number"])
        key = (doc_id, pnum)
        if key in seen_keys:
            raise ValueError(f"Duplicate annotation for {doc_id} page {pnum}.")
        seen_keys.add(key)
        origin_counts[origin] += 1

        payload = ann.get("page_payload")
        if not isinstance(payload, dict):
            raise ValueError(f"Missing page_payload for {doc_id}#p{pnum}.")

        pred = predict_fn(payload)
        true_cat = ann["true_category"]
        pred_cat = str(pred.get("predicted_category") or "UNKNOWN")
        if pred_cat not in PREDICTED_LABELS:
            raise ValueError(f"Classifier returned invalid predicted_category: {pred_cat!r}")

        pages_per_cat[true_cat] += 1
        docs_per_cat[true_cat].add(doc_id)
        confusion[true_cat][pred_cat] += 1
        method_counts[str(pred.get("classification_method") or "unknown")] += 1

        vlm_pred = pred.get("vlm_prediction")
        if isinstance(vlm_pred, dict) and vlm_pred.get("status"):
            vlm_status_counts[str(vlm_pred["status"])] += 1

        if pred_cat == "UNKNOWN":
            unknown_pred_count += 1

        if pred_cat == "NEEDS_REVIEW":
            is_correct_abstention = true_cat == "UNKNOWN" or ann["review_status"] == "ambiguous"
            if is_correct_abstention:
                correct_abstentions += 1
            else:
                incorrect_abstentions += 1
            abstained.append(
                {
                    "document_id": doc_id,
                    "page_number": pnum,
                    "true_category": true_cat,
                    "abstention_type": "safe_unknown_or_ambiguous" if is_correct_abstention else "target_class_abstained",
                    "runner_up_category": pred.get("runner_up_category"),
                    "raw_score": pred.get("raw_score"),
                    "decision_reason": pred.get("decision_reason"),
                }
            )
            if true_cat in ("ARCHITECTURAL", "STRUCTURAL", "MEP") and len(str(payload.get("raw_text") or "").strip()) < 150:
                sparse_drawing_failures.append(
                    {
                        "document_id": doc_id,
                        "page_number": pnum,
                        "true_category": true_cat,
                        "predicted_category": pred_cat,
                        "decision_reason": pred.get("decision_reason"),
                    }
                )
        else:
            if pred_cat == true_cat:
                correct_auto += 1
            else:
                incorrect_auto += 1
                confused_pairs[(true_cat, pred_cat)] += 1
                entry = {
                    "document_id": doc_id,
                    "page_number": pnum,
                    "true_category": true_cat,
                    "predicted_category": pred_cat,
                    "raw_score": pred.get("raw_score"),
                    "decision_reason": pred.get("decision_reason"),
                    "extraction_method": payload.get("extraction_method"),
                    "ocr_confidence": payload.get("ocr_confidence"),
                }
                misclassified.append(entry)

                ocr_conf = payload.get("ocr_confidence")
                if payload.get("extraction_method") == "ocr" and (
                    ocr_conf is None or float(ocr_conf) < 0.75
                ):
                    ocr_noise_failures.append(entry)

                if (
                    true_cat in ("ARCHITECTURAL", "STRUCTURAL", "MEP")
                    and (
                        payload.get("orientation") == "landscape"
                        or int(payload.get("vector_path_count") or 0) >= 15
                    )
                    and len(str(payload.get("raw_text") or "").strip()) < 150
                ):
                    sparse_drawing_failures.append(entry)

    total = len(annotations)
    auto_count = correct_auto + incorrect_auto
    per_class: dict[str, dict[str, Any]] = {}
    macro_f1_vals: list[float] = []
    weighted_f1_num = 0.0
    total_support = 0

    for lbl in GROUND_TRUTH_LABELS:
        tp = confusion[lbl][lbl]
        fp = sum(confusion[other][lbl] for other in GROUND_TRUTH_LABELS if other != lbl)
        fn = sum(confusion[lbl][other] for other in PREDICTED_LABELS if other != lbl)
        support = tp + fn
        prec = (tp / (tp + fp)) if (tp + fp) else 0.0
        rec = (tp / (tp + fn)) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        per_class[lbl] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "support": support,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
        }
        if support > 0:
            macro_f1_vals.append(f1)
            weighted_f1_num += f1 * support
            total_support += support

    macro_f1 = (sum(macro_f1_vals) / len(macro_f1_vals)) if macro_f1_vals else 0.0
    weighted_f1 = (weighted_f1_num / total_support) if total_support else 0.0
    abstention_rate = len(abstained) / total
    coverage = auto_count / total
    selective_acc = (correct_auto / auto_count) if auto_count else 0.0
    unknown_rate = unknown_pred_count / total

    weakest = sorted(
        ((lbl, m["f1"]) for lbl, m in per_class.items() if m["support"] > 0),
        key=lambda x: (x[1], x[0]),
    )[:3]

    return {
        "experiment": experiment_name,
        "classifier_version": classifier_version,
        "is_experimental_diagnostic": is_experimental_diagnostic,
        "allow_synthetic": allow_synthetic,
        "is_genuine_evaluation": (not allow_synthetic) and all(o in GENUINE_ORIGINS for o in origin_counts),
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "metadata": metadata or {},
        "dataset_stats": {
            "total_pages": total,
            "unique_documents": len({d for d, _ in seen_keys}),
            "origin_counts": dict(origin_counts),
            "pages_per_category": dict(pages_per_cat),
            "documents_per_category": {k: len(v) for k, v in sorted(docs_per_cat.items())},
            "ambiguous_page_count": ambiguous_count,
        },
        "summary_metrics": {
            "accuracy_all_pages": round(correct_auto / total, 4),
            "selective_accuracy_auto_only": round(selective_acc, 4),
            "macro_f1": round(macro_f1, 4),
            "weighted_f1": round(weighted_f1, 4),
            "correct_auto_count": correct_auto,
            "incorrect_auto_count": incorrect_auto,
            "needs_review_count": len(abstained),
            "needs_review_rate": round(abstention_rate, 4),
            "correct_abstention_count": correct_abstentions,
            "incorrect_abstention_count": incorrect_abstentions,
            "unknown_predicted_count": unknown_pred_count,
            "unknown_rate": round(unknown_rate, 4),
            "auto_coverage": round(coverage, 4),
            "misclassified_count": len(misclassified),
        },
        "runtime_outcomes": {
            "classification_methods": dict(method_counts),
            "vlm_statuses": dict(vlm_status_counts),
        },
        "unknown_detection": per_class["UNKNOWN"],
        "per_class": per_class,
        "confusion_matrix": confusion,
        "error_analysis": {
            "misclassified_pages": misclassified,
            "abstained_pages": abstained,
            "most_confused_pairs": [
                {"true": t, "predicted": p, "count": cnt}
                for (t, p), cnt in confused_pairs.most_common(10)
            ],
            "weakest_categories": [{"category": c, "f1": f} for c, f in weakest],
            "ocr_noise_failures": ocr_noise_failures,
            "sparse_drawing_failures": sparse_drawing_failures,
        },
    }


def evaluate_classification(
    annotations: list[dict[str, Any]],
    *,
    config: ClassifierConfig | None = None,
    allow_synthetic: bool = False,
) -> dict[str, Any]:
    """Evaluate the unchanged Phase 7C deterministic classifier on reviewed page annotations."""
    cfg = config or ClassifierConfig()
    return _score_predictions(
        annotations,
        lambda payload: classify_page(payload, config=cfg),
        experiment_name="rule_only",
        classifier_version=cfg.classifier_version or CLASSIFIER_VERSION,
        allow_synthetic=allow_synthetic,
        is_experimental_diagnostic=False,
        metadata={"rule_config_version": cfg.classifier_version},
    )


def compare_classification_modes(
    annotations: list[dict[str, Any]],
    *,
    vlm_adapter: Any | None = None,
    rule_config: ClassifierConfig | None = None,
    fusion_policy: HybridFusionPolicy | None = None,
    include_experimental_vlm_only: bool = False,
    allow_synthetic: bool = False,
) -> dict[str, Any]:
    """Compare Rule-only (A), safe Hybrid (B), and optional experimental VLM-only (C) on identical pages.

    Never alters the safe default ``HybridFusionPolicy.accept_vlm_on_rule_unknown=False``.
    """
    r_cfg = rule_config or ClassifierConfig()
    f_pol = fusion_policy or HybridFusionPolicy()
    model_name = getattr(getattr(vlm_adapter, "config", None), "model", None)

    exp_a = evaluate_classification(annotations, config=r_cfg, allow_synthetic=allow_synthetic)
    exp_b = _score_predictions(
        annotations,
        lambda payload: classify_page_hybrid(
            payload,
            vlm_adapter=vlm_adapter,
            rule_config=r_cfg,
            fusion_policy=f_pol,
        ),
        experiment_name="hybrid_safe",
        classifier_version=f_pol.classifier_version,
        allow_synthetic=allow_synthetic,
        is_experimental_diagnostic=False,
        metadata={
            "fusion_policy": asdict(f_pol),
            "vlm_model": model_name,
        },
    )

    result: dict[str, Any] = {
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "allow_synthetic": allow_synthetic,
        "safe_default_preserved": HybridFusionPolicy().accept_vlm_on_rule_unknown is False,
        "page_count": len(annotations),
        "experiment_a_rule_only": exp_a,
        "experiment_b_hybrid": exp_b,
        "experiment_c_vlm_only_diagnostic": None,
    }

    if include_experimental_vlm_only and vlm_adapter is not None:
        def _vlm_only(payload: dict[str, Any]) -> dict[str, Any]:
            r = vlm_adapter.classify(payload.get("raw_text"), metadata=payload)
            cat = r.output.predicted_category.value if (r.ok and r.output) else "UNKNOWN"
            return {
                "predicted_category": cat,
                "classification_method": "experimental_vlm_only_diagnostic",
                "decision_reason": "vlm_direct" if r.ok else (r.error_code or r.status.value),
                "vlm_prediction": r.to_summary_dict(),
            }

        result["experiment_c_vlm_only_diagnostic"] = _score_predictions(
            annotations,
            _vlm_only,
            experiment_name="experimental_vlm_only_diagnostic",
            classifier_version=f"vlm-only:{model_name or 'unknown'}",
            allow_synthetic=allow_synthetic,
            is_experimental_diagnostic=True,
            metadata={"vlm_model": model_name, "warning": "Experimental diagnostic only; never used in production."},
        )

    return result


def _load_annotations_from_dir(annotations_dir: Path, split_doc_ids: set[str] | None) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted(annotations_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data if isinstance(data, list) else [data]
        for item in items:
            if split_doc_ids is None or str(item.get("document_id")) in split_doc_ids:
                records.append(item)
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Phase 7C deterministic page classifier.")
    parser.add_argument("--annotations", required=True, help="Directory of annotation JSON files.")
    parser.add_argument("--split", default=None, help="Optional JSON file containing list of document_ids.")
    parser.add_argument("--output", required=True, help="Output report JSON path.")
    parser.add_argument("--allow-synthetic", action="store_true", help="Allow synthetic records (software tests only).")
    args = parser.parse_args(argv)

    split_ids = None
    if args.split:
        split_data = json.loads(Path(args.split).read_text(encoding="utf-8"))
        split_ids = set(split_data if isinstance(split_data, list) else split_data.get("document_ids", []))

    anns = _load_annotations_from_dir(Path(args.annotations), split_ids)
    report = evaluate_classification(anns, allow_synthetic=args.allow_synthetic)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Wrote evaluation report to {out_path} (pages={report['dataset_stats']['total_pages']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
