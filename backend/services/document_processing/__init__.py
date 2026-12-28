"""Production document extraction core (isolated from FastAPI, DB, and `tests/`)."""

from backend.services.document_processing.boq_ocr_parser import parse_boq_document, parse_boq_page
from backend.services.document_processing.contracts import (
    DeskewConfig,
    DocumentExtractionError,
    ExtractionConfig,
    resolve_docling_python,
    resolve_paddle_python,
)
from backend.services.document_processing.docling_boq_normalizer import normalize_docling_boq
from backend.services.document_processing.extraction_service import (
    extract_document,
    map_to_common_schema,
)
from backend.services.document_processing.pdf_inspector import (
    classify_page_metrics,
    classify_pdf,
    decide_document_route,
    reconcile_multipage_financials,
    validate_pdf_header_and_size,
)
from backend.services.document_processing.subprocess_runner import (
    SubprocessOutcome,
    run_json_subprocess,
    terminate_process_tree,
)

__all__ = [
    "DeskewConfig",
    "DocumentExtractionError",
    "ExtractionConfig",
    "SubprocessOutcome",
    "classify_page_metrics",
    "classify_pdf",
    "decide_document_route",
    "extract_document",
    "map_to_common_schema",
    "normalize_docling_boq",
    "parse_boq_document",
    "parse_boq_page",
    "reconcile_multipage_financials",
    "resolve_docling_python",
    "resolve_paddle_python",
    "run_json_subprocess",
    "terminate_process_tree",
    "validate_pdf_header_and_size",
]
