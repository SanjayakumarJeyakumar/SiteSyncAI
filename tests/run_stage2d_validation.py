"""Stage 2D End-to-End Validation Runner (uses .venv orchestrator -> .venv-paddleocr subprocess).

Does NOT modify boq_ocr_parser.py, docling_boq_normalizer.py, backend, frontend, BIM, or DB.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import time

from tests.document_extraction_router import (
    DEFAULT_DOCLING_PYTHON,
    DEFAULT_PADDLE_PYTHON,
    REPO_ROOT,
    route_and_extract_pdf,
)

FIXTURE_DIR = REPO_ROOT / "tests" / "ocr_samples" / "synthetic_scanned_boq"
RESULTS_DIR = FIXTURE_DIR / "results"

FIXTURES = [
    ("synthetic_boq_clean.pdf", "synthetic_boq_clean.ground_truth.json"),
    ("synthetic_boq_missing_invalid_fields.pdf", "synthetic_boq_missing_invalid_fields.ground_truth.json"),
    ("synthetic_boq_low_quality.pdf", "synthetic_boq_low_quality.ground_truth.json"),
    ("synthetic_boq_skewed.pdf", "synthetic_boq_skewed.ground_truth.json"),
    ("synthetic_blank_page.pdf", "synthetic_blank_page.ground_truth.json"),
    ("synthetic_noise_unreadable.pdf", "synthetic_noise_unreadable.ground_truth.json"),
]

FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")

_RAW_WORKER_CODE = r"""
import json, pathlib, sys, tempfile
repo_root, pdf_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, repo_root)
import pymupdf, cv2, paddle, paddlex
from paddleocr import PaddleOCR
from tests.boq_ocr_parser import parse_boq_document

ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
doc = pymupdf.open(pdf_path)
pages = []
mat = pymupdf.Matrix(300 / 72, 300 / 72)
with tempfile.TemporaryDirectory() as tmp:
    for idx, page in enumerate(doc, start=1):
        img_path = pathlib.Path(tmp) / f"page_{idx}.png"
        page.get_pixmap(matrix=mat, alpha=False).save(img_path)
        for r in ocr.predict(str(img_path)):
            pages.append({"page_number": idx, "image": f"{pathlib.Path(pdf_path).name}#page={idx}", "result": r.json})
doc.close()
parsed = parse_boq_document(pages, source_file=pathlib.Path(pdf_path).name)
parsed["_worker_meta"] = {
    "executable": sys.executable,
    "paddle_version": paddle.__version__,
    "cuda_compiled": paddle.is_compiled_with_cuda(),
    "cv2_version": cv2.__version__,
    "paddlex_version": paddlex.__version__,
    "torch_imported": "torch" in sys.modules,
    "docling_imported": "docling" in sys.modules,
    "raw_region_count": sum(len((p.get("result") or {}).get("res", {}).get("rec_texts", [])) for p in pages),
}
pathlib.Path(out_path).write_text(json.dumps(parsed, ensure_ascii=False), encoding="utf-8")
"""


def _save(name: str, payload: dict) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _compare_to_ground_truth(mapped: dict, gt: dict) -> dict:
    gt_items = gt.get("items") or []
    ext_items = mapped.get("items") or []
    if not gt_items:
        return {"expected_items": 0, "extracted_items": len(ext_items), "field_matches": {}}

    ext_by_code = {it.get("item"): it for it in ext_items if it.get("item")}
    field_matches = {f: {"exact": 0, "total": len(gt_items)} for f in FIELDS}
    mismatches = []

    for g in gt_items:
        code = g["item"]
        e = ext_by_code.get(code)
        if not e:
            mismatches.append({"item": code, "error": "MISSING_ITEM"})
            continue
        for f in FIELDS:
            gv = g.get(f)
            ev = e.get(f)
            # For edge-case invalid numeric strings like "TBD", parser intentionally returns None.
            expected_parsed = None if (f in ("quantity", "rate", "amount") and gv == "TBD") else gv
            if ev == expected_parsed:
                field_matches[f]["exact"] += 1
            else:
                mismatches.append({"item": code, "field": f, "expected": expected_parsed, "got": ev})

    return {
        "expected_items": len(gt_items),
        "extracted_items": len(ext_items),
        "field_matches": field_matches,
        "mismatches": mismatches,
    }


def _provenance_completeness(mapped: dict) -> dict:
    items = mapped.get("items") or []
    non_null_fields = 0
    with_page_and_bbox = 0
    for it in items:
        prov = it.get("provenance") or {}
        for f in FIELDS:
            if it.get(f) is not None:
                non_null_fields += 1
                pf = prov.get(f) or {}
                if pf.get("source_page") is not None and pf.get("bbox") is not None:
                    with_page_and_bbox += 1
    return {
        "non_null_fields": non_null_fields,
        "with_page_and_bbox": with_page_and_bbox,
        "ratio": round(with_page_and_bbox / non_null_fields, 4) if non_null_fields else None,
    }


def _quantify_schema_loss(raw_parsed: dict, mapped: dict) -> dict:
    raw_items = raw_parsed.get("items") or []
    mapped_items = mapped.get("items") or []
    dropped_avg_conf_items = sum(1 for it in raw_items if it.get("average_ocr_confidence") is not None)
    dropped_region_conf_count = 0
    dropped_heuristic_flags_count = 0
    dropped_extra_bboxes_count = 0
    multi_region_fields = []
    confs = []

    for it in raw_items:
        if it.get("average_ocr_confidence") is not None:
            confs.append(it["average_ocr_confidence"])
        dropped_heuristic_flags_count += len(it.get("heuristic_flags") or [])
        prov = it.get("provenance") or {}
        for f in FIELDS:
            entries = prov.get(f) or []
            if isinstance(entries, list) and entries:
                dropped_region_conf_count += sum(1 for e in entries if e.get("confidence") is not None)
                if len(entries) > 1:
                    dropped_extra_bboxes_count += len(entries) - 1
                    multi_region_fields.append({"item": it.get("item"), "field": f, "regions": len(entries)})

    raw_sum = raw_parsed.get("summary") or {}
    return {
        "raw_item_count": len(raw_items),
        "mapped_item_count": len(mapped_items),
        "item_avg_ocr_conf_range": [round(min(confs), 4), round(max(confs), 4)] if confs else None,
        "dropped_average_ocr_confidence_items": dropped_avg_conf_items,
        "dropped_per_region_confidence_entries": dropped_region_conf_count,
        "dropped_heuristic_flag_instances": dropped_heuristic_flags_count,
        "dropped_extra_bboxes_on_multi_region_fields": dropped_extra_bboxes_count,
        "multi_region_fields": multi_region_fields,
        "dropped_summary_keys": sorted(set(raw_sum.keys()) - set((mapped.get("summary") or {}).keys())),
        "dropped_item_keys": sorted(
            (set(raw_items[0].keys()) - set(mapped_items[0].keys())) if raw_items and mapped_items else set()
        ),
    }


def _run_raw_in_paddle_venv(pdf_path: Path) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        out_json = Path(tmp) / "raw.json"
        cmd = [str(DEFAULT_PADDLE_PYTHON), "-c", _RAW_WORKER_CODE, str(REPO_ROOT), str(pdf_path.resolve()), str(out_json)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        if proc.returncode != 0 or not out_json.is_file():
            return {"error": (proc.stderr or proc.stdout or "")[-1000:], "returncode": proc.returncode}
        return json.loads(out_json.read_text(encoding="utf-8"))


def main() -> None:
    print(f"DEFAULT_PADDLE_PYTHON: {DEFAULT_PADDLE_PYTHON}")
    print(f"DEFAULT_DOCLING_PYTHON: {DEFAULT_DOCLING_PYTHON}")
    all_reports = []

    for fname, gt_name in FIXTURES:
        pdf_path = FIXTURE_DIR / fname
        gt = json.loads((FIXTURE_DIR / gt_name).read_text(encoding="utf-8"))
        print(f"Routing {fname} ...")
        routed = route_and_extract_pdf(pdf_path, timeout_seconds=180)
        _save(f"{pdf_path.stem}.routed.json", routed)

        entry = {
            "file": fname,
            "classification": routed["classification"]["route"],
            "engine": routed["document"]["extraction_engine"],
            "status": routed["document"]["extraction_status"],
            "duration_s": routed["document"].get("duration_seconds"),
            "item_count": len(routed["items"]),
            "ground_truth_eval": _compare_to_ground_truth(routed, gt),
            "provenance": _provenance_completeness(routed),
            "summary": routed["summary"],
            "validation": {
                "all_qr_valid": (
                    all(c["valid"] is True for c in routed["validation"]["quantity_rate_check"])
                    if routed["validation"]["quantity_rate_check"]
                    else None
                ),
                "needs_review_items": [c["item"] for c in routed["validation"]["quantity_rate_check"] if c.get("needs_review")],
                "subtotal_check": routed["validation"]["subtotal_check"],
                "gst_check": routed["validation"]["gst_check"],
                "grand_total_check": routed["validation"]["grand_total_check"],
                "warnings": routed["validation"]["warnings"],
            },
            "error": routed.get("error"),
        }

        if routed["classification"]["route"] == "paddleocr" and routed["document"]["extraction_status"] in ("SUCCESS", "EMPTY_EXTRACTION"):
            raw = _run_raw_in_paddle_venv(pdf_path)
            _save(f"{pdf_path.stem}.raw_parsed.json", raw)
            if "error" not in raw:
                entry["worker_meta"] = raw.get("_worker_meta")
                entry["schema_loss"] = _quantify_schema_loss(raw, routed)

        all_reports.append(entry)
        print(f"  -> status={entry['status']} engine={entry['engine']} items={entry['item_count']} dur={entry['duration_s']}s")

    _save("stage2d_e2e_report.json", {"runs": all_reports})
    print("Stage 2D end-to-end validation complete.")


if __name__ == "__main__":
    main()
