"""Production contracts, configuration, and structured errors for document extraction.

Pure Python standard library — safe to import in any environment without heavy deps.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DOCLING_PYTHON = REPO_ROOT / ".venv-docling" / "Scripts" / "python.exe"
DEFAULT_PADDLE_PYTHON = REPO_ROOT / ".venv-paddleocr" / "Scripts" / "python.exe"
DEFAULT_DOCLING_RUNNER = REPO_ROOT / "backend" / "workers" / "runners" / "docling_runner.py"
DEFAULT_PADDLE_RUNNER = REPO_ROOT / "backend" / "workers" / "runners" / "paddleocr_runner.py"

MIN_DIGITAL_CHARS = 50
MIN_EMPTY_CHARS = 10
SCANNED_IMAGE_COVERAGE_THRESHOLD = 0.50
EMPTY_IMAGE_COVERAGE_THRESHOLD = 0.05

DEFAULT_MAX_PDF_BYTES = 100 * 1024 * 1024  # 100 MB
DEFAULT_MAX_PDF_PAGES = 200
DEFAULT_RENDER_DPI = 300
DEFAULT_MAX_RENDER_DIMENSION_PX = 3600
DEFAULT_DIGITAL_TIMEOUT_SECONDS = 180
DEFAULT_OCR_PAGE_TIMEOUT_SECONDS = 180

DEFAULT_ENABLE_DESKEW = True
DEFAULT_DESKEW_THRESHOLD_DEG = 0.5
DEFAULT_DESKEW_MAX_CORRECTION_DEG = 12.0
DEFAULT_DESKEW_MAX_WEIGHTED_MAD_DEG = 0.45
DEFAULT_DESKEW_MIN_LINE_COUNT = 10
DEFAULT_DESKEW_EXPAND_CANVAS = True

EXPECTED_BOQ_FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")


class DocumentExtractionError(RuntimeError):
    """Structured extraction error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retryable = retryable


def resolve_docling_python(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    env = os.getenv("DOCLING_PYTHON", "").strip()
    return Path(env) if env else DEFAULT_DOCLING_PYTHON


def resolve_paddle_python(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    env = os.getenv("PADDLEOCR_PYTHON", "").strip()
    return Path(env) if env else DEFAULT_PADDLE_PYTHON


@dataclass(frozen=True)
class DeskewConfig:
    enabled: bool = DEFAULT_ENABLE_DESKEW
    threshold_deg: float = DEFAULT_DESKEW_THRESHOLD_DEG
    max_correction_deg: float = DEFAULT_DESKEW_MAX_CORRECTION_DEG
    max_weighted_mad_deg: float = DEFAULT_DESKEW_MAX_WEIGHTED_MAD_DEG
    min_line_count: int = DEFAULT_DESKEW_MIN_LINE_COUNT
    expand_canvas: bool = DEFAULT_DESKEW_EXPAND_CANVAS
    max_dilated_fg_ratio: float = 0.90

    def to_dict(self) -> dict[str, Any]:
        return {
            "enable_deskew": self.enabled,
            "threshold_deg": self.threshold_deg,
            "max_correction_deg": self.max_correction_deg,
            "max_weighted_mad_deg": self.max_weighted_mad_deg,
            "min_line_count": self.min_line_count,
            "expand_canvas": self.expand_canvas,
            "max_dilated_fg_ratio": self.max_dilated_fg_ratio,
        }


@dataclass(frozen=True)
class ExtractionConfig:
    docling_python: Path | None = None
    paddle_python: Path | None = None
    docling_runner: Path = DEFAULT_DOCLING_RUNNER
    paddle_runner: Path = DEFAULT_PADDLE_RUNNER
    digital_timeout_seconds: int = DEFAULT_DIGITAL_TIMEOUT_SECONDS
    page_timeout_seconds: int = DEFAULT_OCR_PAGE_TIMEOUT_SECONDS
    render_dpi: int = DEFAULT_RENDER_DPI
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES
    max_pdf_pages: int = DEFAULT_MAX_PDF_PAGES
    deskew: DeskewConfig = DeskewConfig()
    document_type: str = "BOQ"
