"""Shared multi-category evidence extraction and policy classifier (Phase 7F.9.2, rules-v2.1.0).

Pure Python standard library — zero external APIs, zero LLM calls, zero heavy ML imports.
Preserves the exact public ``PageDocumentCategory`` taxonomy and output schema while
replacing per-category prose fallbacks with:
- Typed, traceable evidence channels (headings, body_text, validated_tables,
  ocr_header_lines, ocr_item_rows, drawing_signals, form_signals, negative_context_signals).
- Faux-bold duplicate text normalization (non-destructive; original page records untouched).
- Strict global channel separation (headings -> headings only; table_headers -> validated tables only).
- One declarative ``CategoryPolicy`` registry across all 8 target categories.
- Safe drawing layout gating (strong vs weak title-block separation; weak metadata alone and
  table-border vectors on portrait pages never trigger drawing layout).
- Conflict abstention when drawing evidence conflicts with contract/tender negative context.
- Mixed-purpose ``BOQ_PREAMBLE`` handling (routes to ``NEEDS_REVIEW`` with diagnostic subtype preserved).

IMPORTANT: ``raw_score`` is an uncalibrated additive evidence score, NOT a probability.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any

CLASSIFIER_VERSION = "rules-v2.1.0"
CLASSIFICATION_METHOD = "deterministic_rules_layout"


class PageDocumentCategory(str, Enum):
    BOQ = "BOQ"
    INVOICE = "INVOICE"
    PAYMENT_CERTIFICATE = "PAYMENT_CERTIFICATE"
    QUOTATION = "QUOTATION"
    ARCHITECTURAL = "ARCHITECTURAL"
    STRUCTURAL = "STRUCTURAL"
    MEP = "MEP"
    SPECIFICATION = "SPECIFICATION"
    UNKNOWN = "UNKNOWN"
    NEEDS_REVIEW = "NEEDS_REVIEW"


TARGET_CATEGORIES: tuple[PageDocumentCategory, ...] = (
    PageDocumentCategory.BOQ,
    PageDocumentCategory.INVOICE,
    PageDocumentCategory.PAYMENT_CERTIFICATE,
    PageDocumentCategory.QUOTATION,
    PageDocumentCategory.ARCHITECTURAL,
    PageDocumentCategory.STRUCTURAL,
    PageDocumentCategory.MEP,
    PageDocumentCategory.SPECIFICATION,
)


@dataclass(frozen=True)
class SignalRule:
    """One weighted deterministic pattern rule."""

    name: str
    pattern: str
    weight: float
    signal_type: str  # "heading" | "table_header" | "keyword" | "drawing_id" | "title_block" | "standard"
    is_regex: bool = False
    signal_group: str | None = None


@dataclass(frozen=True)
class CategoryPolicy:
    """Declarative validation policy evaluated by the single shared classifier engine."""

    layout_mode: str = "prose"  # "tabular" | "drawing" | "prose"
    require_drawing_signal: bool = False
    require_form_or_heading: bool = False
    min_form_signals: int = 0
    block_on_negative_context_without_structure: bool = False
    allow_negative_context_override_with_strong_structure: bool = True


@dataclass(frozen=True)
class ClassifierConfig:
    """Configurable rule weights, category policies, and abstention thresholds."""

    classifier_version: str = CLASSIFIER_VERSION
    min_category_score: float = 4.5
    min_distinct_signals: int = 2
    ambiguity_margin: float = 2.0
    ambiguity_ratio: float = 0.80
    runner_up_conflict_factor: float = 0.65
    strong_conflict_score: float = 10.0
    drawing_layout_bonus: float = 1.5
    tabular_layout_bonus: float = 1.0
    large_format_pt: float = 1000.0
    high_vector_count: int = 25
    rules: dict[PageDocumentCategory, tuple[SignalRule, ...]] = field(default_factory=lambda: DEFAULT_CATEGORY_RULES)
    policies: dict[PageDocumentCategory, CategoryPolicy] = field(default_factory=lambda: DEFAULT_CATEGORY_POLICIES)


def _kw(
    name: str,
    phrase: str,
    weight: float,
    signal_type: str = "keyword",
    signal_group: str | None = None,
) -> SignalRule:
    return SignalRule(name=name, pattern=phrase, weight=weight, signal_type=signal_type, is_regex=False, signal_group=signal_group)


def _rx(
    name: str,
    regex: str,
    weight: float,
    signal_type: str,
    signal_group: str | None = None,
) -> SignalRule:
    return SignalRule(name=name, pattern=regex, weight=weight, signal_type=signal_type, is_regex=True, signal_group=signal_group)


DEFAULT_CATEGORY_POLICIES: dict[PageDocumentCategory, CategoryPolicy] = {
    PageDocumentCategory.BOQ: CategoryPolicy(
        layout_mode="tabular",
        block_on_negative_context_without_structure=True,
    ),
    PageDocumentCategory.INVOICE: CategoryPolicy(
        layout_mode="tabular",
        require_form_or_heading=True,
        min_form_signals=2,
        block_on_negative_context_without_structure=True,
    ),
    PageDocumentCategory.PAYMENT_CERTIFICATE: CategoryPolicy(
        layout_mode="tabular",
        require_form_or_heading=True,
        min_form_signals=2,
        block_on_negative_context_without_structure=True,
    ),
    PageDocumentCategory.QUOTATION: CategoryPolicy(
        layout_mode="tabular",
        require_form_or_heading=True,
        min_form_signals=2,
        block_on_negative_context_without_structure=True,
    ),
    PageDocumentCategory.ARCHITECTURAL: CategoryPolicy(
        layout_mode="drawing",
        require_drawing_signal=True,
        block_on_negative_context_without_structure=True,
    ),
    PageDocumentCategory.STRUCTURAL: CategoryPolicy(
        layout_mode="drawing",
        require_drawing_signal=True,
        block_on_negative_context_without_structure=True,
    ),
    PageDocumentCategory.MEP: CategoryPolicy(
        layout_mode="drawing",
        require_drawing_signal=True,
        block_on_negative_context_without_structure=True,
    ),
    PageDocumentCategory.SPECIFICATION: CategoryPolicy(
        layout_mode="prose",
    ),
}

DEFAULT_CATEGORY_RULES: dict[PageDocumentCategory, tuple[SignalRule, ...]] = {
    PageDocumentCategory.BOQ: (
        _kw("boq_heading", "bill of quantities", 4.5, "heading", signal_group="boq_term"),
        _kw("soq_heading", "schedule of quantities", 4.5, "heading", signal_group="boq_term"),
        _kw("abstract_cost", "abstract of cost", 3.5, "heading", signal_group="boq_term"),
        _kw("boq_short", "boq", 2.0, "keyword", signal_group="boq_term"),
        _kw("hdr_item_no", "item no", 2.0, "table_header"),
        _kw("hdr_item_code", "item code", 2.0, "table_header"),
        _kw("hdr_description", "description", 1.5, "table_header"),
        _kw("hdr_qty", "qty", 2.0, "table_header", signal_group="boq_qty"),
        _kw("hdr_quantity", "quantity", 2.0, "table_header", signal_group="boq_qty"),
        _kw("hdr_unit", "unit", 1.5, "table_header"),
        _kw("hdr_rate", "rate", 2.0, "table_header"),
        _kw("hdr_amount", "amount", 1.5, "table_header"),
        _kw("kw_work_item", "work item", 2.0, "keyword"),
        _kw("kw_excavation", "excavation", 1.5, "keyword"),
        _kw("kw_earthwork", "earthwork", 1.5, "keyword"),
        _kw("kw_pcc", "pcc", 1.5, "keyword"),
        _kw("kw_rcc", "rcc", 1.0, "keyword"),
        _kw("kw_brickwork", "brickwork", 1.5, "keyword"),
        _kw("kw_plastering", "plastering", 1.5, "keyword"),
        _kw("kw_sub_total", "subtotal", 1.0, "keyword"),
    ),
    PageDocumentCategory.INVOICE: (
        _kw("inv_tax_heading", "tax invoice", 4.5, "heading", signal_group="inv_term"),
        _kw("inv_heading", "invoice", 2.5, "heading", signal_group="inv_term"),
        _kw("inv_number", "invoice no", 3.0, "keyword", signal_group="inv_no"),
        _kw("inv_number_full", "invoice number", 3.0, "keyword", signal_group="inv_no"),
        _kw("inv_date", "invoice date", 2.5, "keyword"),
        _kw("inv_supplier", "supplier", 2.0, "keyword", signal_group="inv_party"),
        _kw("inv_vendor", "vendor", 2.0, "keyword", signal_group="inv_party"),
        _kw("inv_gstin", "gstin", 2.5, "keyword"),
        _kw("inv_taxable", "taxable value", 3.0, "table_header"),
        _kw("inv_hsn", "hsn/sac", 2.5, "table_header"),
        _kw("inv_cgst", "cgst", 2.0, "keyword"),
        _kw("inv_sgst", "sgst", 2.0, "keyword"),
        _kw("inv_igst", "igst", 2.0, "keyword"),
        _kw("inv_gst", "gst", 1.0, "keyword"),
        _kw("inv_total_due", "total due", 3.0, "keyword"),
        _kw("inv_bill_to", "bill to", 2.0, "keyword"),
        _kw("inv_bank", "ifsc", 1.5, "keyword"),
    ),
    PageDocumentCategory.PAYMENT_CERTIFICATE: (
        _kw("pc_ipc_heading", "interim payment certificate", 4.5, "heading", signal_group="pc_term"),
        _kw("pc_cert_heading", "certificate of payment", 4.5, "heading", signal_group="pc_term"),
        _kw("pc_memo_heading", "memorandum for payment", 4.5, "heading", signal_group="pc_term"),
        _kw("pc_heading", "payment certificate", 4.5, "heading", signal_group="pc_term"),
        _kw("pc_ra_bill", "running account bill", 4.0, "heading", signal_group="pc_bill"),
        _kw("pc_ra_short", "ra bill", 3.5, "heading", signal_group="pc_bill"),
        _kw("pc_r_bill", "r. bill no", 3.5, "keyword", signal_group="pc_bill"),
        _kw("pc_cert_no", "certificate no", 3.0, "keyword", signal_group="pc_no"),
        _kw("pc_cert_number", "certificate number", 3.0, "keyword", signal_group="pc_no"),
        _kw("pc_certified_amt", "certified amount", 3.5, "keyword"),
        _kw("pc_this_is_to_certify", "this is to certify", 3.0, "keyword"),
        _kw("pc_work_completed", "work completed", 2.5, "keyword"),
        _kw("pc_payment_due", "payment due", 2.5, "keyword"),
        _kw("pc_contractor", "contractor", 1.5, "keyword"),
        _kw("pc_client", "client:", 1.5, "keyword"),
        _kw("pc_retention", "retention", 3.0, "keyword"),
        _kw("pc_secured_adv", "secured advance", 2.5, "keyword"),
        _kw("pc_prev_cert", "previous certified", 3.0, "table_header"),
        _kw("pc_this_cert", "this certificate", 3.0, "table_header"),
        _kw("pc_prev_bill", "previous bill", 2.5, "keyword"),
        _kw("pc_advance_recovery", "advance recovery", 2.5, "keyword"),
    ),
    PageDocumentCategory.QUOTATION: (
        _kw("qt_heading", "quotation", 4.0, "heading", signal_group="qt_term"),
        _kw("qt_rfq", "request for quotation", 3.5, "heading", signal_group="qt_term"),
        _kw("qt_price_offer", "price offer", 3.5, "heading", signal_group="qt_term"),
        _kw("qt_no", "quotation no", 3.0, "keyword", signal_group="qt_no"),
        _kw("qt_number", "quotation number", 3.0, "keyword", signal_group="qt_no"),
        _kw("qt_ref", "quote ref", 2.5, "keyword", signal_group="qt_no"),
        _kw("qt_validity", "validity", 2.5, "keyword", signal_group="qt_valid"),
        _kw("qt_valid_for", "quotation valid", 3.0, "keyword", signal_group="qt_valid"),
        _kw("qt_valid_until", "valid until", 2.5, "keyword", signal_group="qt_valid"),
        _kw("qt_unit_price", "unit price", 2.5, "table_header"),
        _kw("qt_proposed_rate", "proposed rate", 3.0, "keyword"),
        _kw("qt_offer_terms", "offer terms", 3.0, "keyword"),
        _kw("qt_subtotal", "subtotal", 1.5, "keyword"),
        _kw("qt_total_est", "total estimated cost", 3.0, "keyword"),
        _kw("qt_delivery", "delivery period", 2.0, "keyword"),
        _kw("qt_lead_time", "lead time", 1.5, "keyword"),
        _kw("qt_terms", "terms and conditions", 1.5, "keyword"),
    ),
    PageDocumentCategory.ARCHITECTURAL: (
        _kw("arch_heading", "architectural", 3.0, "heading"),
        _kw("arch_floor_plan", "floor plan", 3.5, "keyword"),
        _kw("arch_elevation", "elevation", 2.5, "keyword"),
        _kw("arch_section", "section", 1.5, "keyword"),
        _kw("arch_room_layout", "room layout", 3.0, "keyword"),
        _kw("arch_door_sched", "door schedule", 2.5, "keyword"),
        _kw("arch_window_sched", "window schedule", 2.5, "keyword"),
        _kw("arch_finish_sched", "finish schedule", 2.5, "keyword"),
        _kw("arch_title_block", "architectural drawing", 3.5, "title_block"),
        _kw("arch_ffl", "ffl", 1.5, "keyword"),
        _kw("arch_corridor", "corridor", 1.5, "keyword"),
        _kw("arch_staircase", "staircase", 1.5, "keyword"),
        _rx("arch_dwg_id", r"\b(?:A|AR)-\d{2,4}[A-Z]?\b", 4.0, "drawing_id"),
    ),
    PageDocumentCategory.STRUCTURAL: (
        _kw("str_heading", "structural", 3.0, "heading"),
        _kw("str_title_block", "structural drawing", 3.5, "title_block"),
        _kw("str_foundation", "foundation", 2.5, "keyword"),
        _kw("str_footing", "footing", 2.5, "keyword"),
        _kw("str_column", "column", 2.0, "keyword"),
        _kw("str_beam", "beam", 2.0, "keyword"),
        _kw("str_slab", "slab", 2.0, "keyword"),
        _kw("str_reinf", "reinforcement", 3.0, "keyword"),
        _kw("str_bbs", "bar bending schedule", 3.5, "keyword"),
        _kw("str_stirrup", "stirrup", 2.5, "keyword"),
        _kw("str_rebar", "rebar", 2.5, "keyword"),
        _rx("str_steel_grade", r"\bfe\s*(?:415|500|550)[d]?\b", 2.0, "standard"),
        _rx("str_dwg_id", r"\b(?:S|ST|STR)-\d{2,4}[A-Z]?\b", 4.0, "drawing_id"),
    ),
    PageDocumentCategory.MEP: (
        _kw("mep_heading", "mep", 3.0, "heading"),
        _kw("mep_electrical", "electrical", 2.5, "keyword"),
        _kw("mep_plumbing", "plumbing", 2.5, "keyword"),
        _kw("mep_hvac", "hvac", 3.0, "keyword"),
        _kw("mep_mechanical", "mechanical", 2.0, "keyword"),
        _kw("mep_lighting", "lighting", 2.5, "keyword"),
        _kw("mep_cable", "cable tray", 2.5, "keyword"),
        _kw("mep_cable_kw", "cable layout", 2.5, "keyword"),
        _kw("mep_pipe", "pipe layout", 2.5, "keyword"),
        _kw("mep_conduit", "conduit", 2.0, "keyword"),
        _kw("mep_duct", "duct", 2.0, "keyword"),
        _kw("mep_sld", "single line diagram", 3.5, "heading"),
        _kw("mep_ahu", "ahu", 2.0, "keyword"),
        _kw("mep_db", "distribution board", 2.5, "keyword"),
        _kw("mep_sprinkler", "sprinkler", 2.0, "keyword"),
        _rx("mep_dwg_id", r"\b(?:M|E|P|MEP|HVAC|EL|PL)-\d{2,4}[A-Z]?\b", 4.0, "drawing_id"),
    ),
    PageDocumentCategory.SPECIFICATION: (
        _kw("spec_heading", "technical specification", 4.5, "heading", signal_group="spec_term"),
        _kw("spec_heading_short", "specification", 3.0, "heading", signal_group="spec_term"),
        _kw("spec_material_req", "material requirement", 3.0, "keyword", signal_group="spec_mat"),
        _kw("spec_material_reqs", "material requirements", 3.0, "keyword", signal_group="spec_mat"),
        _kw("spec_tech_std", "technical standard", 2.5, "keyword"),
        _kw("spec_perf_req", "performance requirement", 2.5, "keyword"),
        _kw("spec_install_method", "installation method", 2.5, "keyword"),
        _kw("spec_testing", "testing and acceptance", 3.5, "keyword"),
        _kw("spec_acceptance", "acceptance criteria", 3.0, "keyword"),
        _kw("spec_shall_conform", "shall conform", 2.5, "keyword"),
        _kw("spec_workmanship", "workmanship", 2.0, "keyword"),
        _kw("spec_qa", "quality assurance", 2.0, "keyword"),
        _kw("spec_clause", "clause", 1.5, "keyword"),
        _rx("spec_std_code", r"\b(?:IS\s*\d{3,5}|ASTM\s*[A-Z]\d+|BS\s*EN\s*\d+)\b", 2.5, "standard"),
    ),
}

_SCALE_RE = re.compile(r"\b(?:scale\s*[:=-]?\s*1\s*:\s*\d{1,4}|1\s*:\s*(?:20|25|50|75|100|150|200|250|500))\b", re.IGNORECASE)
_STRONG_TITLE_BLOCK_RE = re.compile(
    r"\b(?:dwg|drg|sheet)\s*no\.?\s*[:#=-]?\s*(?=[A-Z0-9/-]*\d)[A-Z0-9][A-Z0-9/-]*\b",
    re.IGNORECASE,
)
_WEAK_TITLE_BLOCK_LABEL_VALUE_RE = re.compile(
    r"\b(?:drawn\s*by|checked\s*by|approved\s*by|rev(?:ision)?)\s*[:=-]\s*\S+",
    re.IGNORECASE,
)
_WEAK_TITLE_BLOCK_RE = re.compile(
    r"\b(?:drawn\s*by|checked\s*by|approved\s*by|rev(?:ision)?\s*[:=-])\b",
    re.IGNORECASE,
)
_ANY_DWG_ID_RE = re.compile(r"\b(?:A|AR|S|ST|STR|M|E|P|MEP|HVAC|EL|PL)-\d{2,4}[A-Z]?\b", re.IGNORECASE)

_NON_BOQ_TENDER_HEADING_RE = re.compile(
    r"\b(?:"
    r"table\s+of\s+contents|contents|"
    r"instructions\s+to\s+(?:bidders|tenderers)|"
    r"conditions\s+of\s+contract|general\s+conditions|special\s+conditions|"
    r"eligibility\s+criteria|qualification\s+criteria|similar\s+nature\s+of\s+work|"
    r"form\s+of\s+(?:bid|tender)|letter\s+of\s+bid|"
    r"completion\s+certificate|work\s+experience|"
    r"notice\s+inviting|list\s+of\s+important\s+dates|form\s+of\s+affidavit"
    r")\b",
    re.IGNORECASE,
)
_MIXED_SECTION_HEADING_RE = re.compile(
    r"\b(?:other\s+terms\s*(?:&|and)\s*conditions|log\s*in\s*name|password|"
    r"instructions\s+to\s+(?:bidders|tenderers)|e-?procurement|disclaimer)\b",
    re.IGNORECASE,
)
_NEGATIVE_CONTEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("earnest_money", re.compile(r"\bearnest\s+money\b|\bemd\s+amount\b", re.IGNORECASE)),
    ("arbitration", re.compile(r"\barbitration\b|\barbitrator\b", re.IGNORECASE)),
    ("water_supply_clause", re.compile(r"\bwater\s+supply\b.*\barrangements?\b|\b37\.0\s+water\s+supply\b", re.IGNORECASE)),
    ("worker_safety_ppe", re.compile(r"\bworkers?\s+employed\b|\bprotective\s+(?:footwear|goggles)\b", re.IGNORECASE)),
    ("tender_instructions", re.compile(r"\binstructions\s+to\s+(?:bidders|tenderers)\b|\blog\s*in\s*name\b", re.IGNORECASE)),
    ("eligibility_criteria", re.compile(r"\beligibility\s+criteria\b|\bqualification\s+criteria\b", re.IGNORECASE)),
    ("contract_clause", re.compile(r"\bconditions\s+of\s+contract\b|\bgeneral\s+condition\s+of\s+contract\b", re.IGNORECASE)),
)
_BOQ_STANDALONE_HEADING_RE = re.compile(
    r"\b(?:bill\s+of\s+quantities|schedule\s+of\s+quantities|abstract\s+of\s+cost)\b",
    re.IGNORECASE,
)
_BOQ_PREAMBLE_RE = re.compile(r"\bpreamble\b", re.IGNORECASE)
_BOQ_PREAMBLE_PROSE_RE = re.compile(
    r"\b(?:basis\s+of\s+payment|estimated\s+quantit|rates\s+and\s+prices\s+tendered|"
    r"schedule\s+of\s+rates|read\s+in\s+conjunction)\b",
    re.IGNORECASE,
)
_BOQ_COL_CONCEPTS: dict[str, re.Pattern[str]] = {
    "item_no": re.compile(r"\b(?:item\s*(?:no|code|#)?|sl\.?\s*no\.?|sr\.?\s*no\.?|s\.?\s*no\.?)\b", re.IGNORECASE),
    "description": re.compile(r"\b(?:description|particulars|work\s+item)\b", re.IGNORECASE),
    "unit": re.compile(r"\b(?:unit|uom)\b", re.IGNORECASE),
    "quantity": re.compile(r"\b(?:qty|quantity|quantities)\b", re.IGNORECASE),
    "rate": re.compile(r"(?<!accepted\s)(?<!quoted\s)\b(?:rate|unit\s+rate)\b", re.IGNORECASE),
    "amount": re.compile(r"\b(?:amount|total\s+amount)\b(?!\s+put\s+to\s+tender)", re.IGNORECASE),
}
_ITEM_NUM_CELL_RE = re.compile(r"^\s*\d+(?:\.\d+)*[a-z]?\s*\.?\s*$", re.IGNORECASE)
_NUMERIC_CELL_RE = re.compile(r"^\s*(?:₹|rs\.?|inr|\$)?\s*[\d,]+(?:\.\d+)?\s*$", re.IGNORECASE)
_OCR_ITEM_ROW_RE = re.compile(
    r"^\s*\d+(?:\.\d+)*[a-z]?\s+[A-Za-z].*\b\d+(?:,\d{3})*(?:\.\d+)?\b",
    re.IGNORECASE,
)
_BOQ_UNIT_TOKEN_RE = re.compile(
    r"\b(?:cum|sqm|rmt|kg|mt|nos?|each|l\.?s\.?|m3|m2|m\.?t\.?|bag[s]?|lit(?:re|er)?s?)\b",
    re.IGNORECASE,
)

# Labeled form-field signals (require structured field presence, not isolated prose words).
_FORM_SIGNAL_PATTERNS: dict[PageDocumentCategory, tuple[tuple[str, re.Pattern[str]], ...]] = {
    PageDocumentCategory.INVOICE: (
        ("inv_no", re.compile(r"\binvoice\s*(?:no|number|#)\s*[:.-]?\s*[a-z0-9/-]+", re.IGNORECASE)),
        ("inv_date", re.compile(r"\binvoice\s+date\b", re.IGNORECASE)),
        ("gstin", re.compile(r"\bgstin\s*[:.-]?\s*[a-z0-9]{10,16}", re.IGNORECASE)),
        ("supplier_vendor", re.compile(r"\b(?:supplier|vendor)\s*:", re.IGNORECASE)),
        ("bill_to", re.compile(r"\bbill\s+to\s*:", re.IGNORECASE)),
        ("tax_breakdown", re.compile(r"\b(?:cgst|sgst|igst|taxable\s+value|hsn/sac)\b", re.IGNORECASE)),
        ("total_due", re.compile(r"\btotal\s+due\b", re.IGNORECASE)),
    ),
    PageDocumentCategory.PAYMENT_CERTIFICATE: (
        ("cert_no", re.compile(r"\bcertificate\s*(?:no|number)\s*[:.]", re.IGNORECASE)),
        ("bill_no", re.compile(r"\b(?:r\.?\s*bill\s*no|ra\s*bill\s*no|contract'?s?\s*bill\s*no)\b", re.IGNORECASE)),
        ("certify_stmt", re.compile(r"\bthis\s+is\s+to\s+certify\b", re.IGNORECASE)),
        ("memo_heading", re.compile(r"\bmemorandum\s+for\s+payment\b", re.IGNORECASE)),
        ("client_field", re.compile(r"\bclient\s*:", re.IGNORECASE)),
        ("contractor_field", re.compile(r"\bcontractor\s*:", re.IGNORECASE)),
        ("certified_amount", re.compile(r"\bcertified\s+amount\b", re.IGNORECASE)),
        ("retention_money", re.compile(r"\bretention\s+(?:money|\d+%|:)", re.IGNORECASE)),
        ("secured_advance", re.compile(r"\bsecured\s+advance\b", re.IGNORECASE)),
    ),
    PageDocumentCategory.QUOTATION: (
        ("qt_no", re.compile(r"\b(?:quotation\s*(?:no|number)|quote\s*ref)\s*[:.-]?\s*[a-z0-9/-]+", re.IGNORECASE)),
        ("qt_valid", re.compile(r"\b(?:quotation\s+valid|valid\s+until|validity\s*:)\b", re.IGNORECASE)),
        ("qt_total", re.compile(r"\b(?:subtotal|total\s+estimated\s+cost)\s*:", re.IGNORECASE)),
        ("qt_terms", re.compile(r"\b(?:offer\s+terms|terms\s+and\s+conditions|proposed\s+rate|payment\s+terms\s*:)\b", re.IGNORECASE)),
        ("qt_delivery", re.compile(r"\b(?:delivery\s+period|lead\s+time)\s*:", re.IGNORECASE)),
    ),
}


def dedupe_faux_bold_text(text: str) -> str:
    """Collapse consecutive repeated identical phrases/segments from faux-bold PDF layers."""
    if not text:
        return ""
    s = re.sub(r"\s+", " ", text).strip()
    # Collapse exact 2x/3x consecutive repeats of phrases >= 12 chars.
    return re.sub(r"(.{12,}?)(?:\s+\1){1,3}", r"\1", s, flags=re.IGNORECASE)


def _is_valid_table(table: dict[str, Any]) -> bool:
    """Reject bogus Docling prose-box tables while preserving genuine and headerless tables."""
    if not isinstance(table, dict):
        return False
    headers = [str(h or "").strip() for h in (table.get("headers") or [])]
    non_empty_headers = [h for h in headers if h]
    rows = table.get("rows") or []
    col_count = int(table.get("col_count") or len(headers) or 0)
    declared_rows = int(table.get("row_count") or len(rows) or 0)

    if col_count < 2:
        return False
    if rows and len(rows) < 2:
        return False
    if not rows and declared_rows < 2:
        return False

    # Reject single long-paragraph cells wrapped as "table headers" by Docling.
    if non_empty_headers and len(non_empty_headers) == 1 and len(non_empty_headers[0]) > 100:
        return False
    if any(len(h) > 160 for h in non_empty_headers):
        return False

    if rows and len(non_empty_headers) < 2:
        long_para_cells = sum(
            1
            for r in rows
            if isinstance(r, list) and any(len(str(c or "").strip()) > 200 for c in r)
        )
        if long_para_cells >= 1:
            return False
    return True


@dataclass(frozen=True)
class PageFeatures:
    page_number: int
    status: str
    raw_text: str
    normalized_text: str
    headings_text: str
    table_headers_text: str
    title_block_text: str
    validated_tables: tuple[dict[str, Any], ...]
    rejected_table_count: int
    ocr_header_lines: tuple[str, ...]
    ocr_item_rows: tuple[str, ...]
    form_signals: dict[PageDocumentCategory, tuple[str, ...]]
    negative_context_signals: tuple[str, ...]
    table_count: int
    max_col_count: int
    max_row_count: int
    orientation: str | None
    page_width_pt: float | None
    page_height_pt: float | None
    image_coverage: float
    vector_path_count: int
    has_scale_indicator: bool
    has_strong_title_block: bool
    has_weak_title_block: bool
    has_title_block_indicator: bool
    has_drawing_id: bool
    is_large_format: bool
    has_strict_drawing_layout: bool


def extract_page_features(
    page: dict[str, Any],
    *,
    large_format_pt: float = 1000.0,
    high_vector_count: int = 25,
) -> PageFeatures:
    """Extract typed, deduplicated, traceable evidence channels from a Phase 7B page dict."""
    pnum = int(page.get("page_number") or 1)
    status = str(page.get("status") or "ok")
    raw_text = str(page.get("raw_text") or "")
    deduped_lines: list[str] = []
    for ln in raw_text.splitlines():
        clean_ln = dedupe_faux_bold_text(ln)
        if clean_ln:
            deduped_lines.append(clean_ln)
    norm_text = " ".join(deduped_lines).lower()

    blocks = page.get("text_blocks") or []
    heading_parts: list[str] = []
    title_block_parts: list[str] = []

    pw = page.get("page_width_pt")
    ph = page.get("page_height_pt")
    pw_f = float(pw) if isinstance(pw, (int, float)) else None
    ph_f = float(ph) if isinstance(ph, (int, float)) else None

    for b in blocks:
        if not isinstance(b, dict):
            continue
        txt = dedupe_faux_bold_text(str(b.get("text") or ""))
        if not txt:
            continue
        lbl = str(b.get("label") or "").lower()
        if lbl in ("title", "section_header", "page_header"):
            heading_parts.append(txt)
        bb = b.get("bbox")
        if (
            isinstance(bb, (list, tuple))
            and len(bb) == 4
            and pw_f
            and ph_f
            and float(bb[0]) >= pw_f * 0.55
            and float(bb[1]) >= ph_f * 0.65
        ):
            title_block_parts.append(txt)

    if not heading_parts and deduped_lines:
        heading_parts.extend(deduped_lines[: max(1, min(4, len(deduped_lines)))])

    if not title_block_parts and deduped_lines:
        for ln in deduped_lines[-6:]:
            if len(ln) <= 100 and (
                _STRONG_TITLE_BLOCK_RE.search(ln)
                or _SCALE_RE.search(ln)
                or _WEAK_TITLE_BLOCK_LABEL_VALUE_RE.search(ln)
            ):
                title_block_parts.append(ln)

    raw_tables = page.get("tables") or []
    valid_tables: list[dict[str, Any]] = []
    rejected_cnt = 0
    header_parts: list[str] = []
    max_cols = 0
    max_rows = 0
    for tbl in raw_tables:
        if _is_valid_table(tbl):
            valid_tables.append(tbl)
            hdrs = tbl.get("headers") or []
            header_parts.extend(str(h).strip() for h in hdrs if str(h).strip())
            max_cols = max(max_cols, int(tbl.get("col_count") or len(hdrs) or 0))
            max_rows = max(max_rows, int(tbl.get("row_count") or len(tbl.get("rows") or []) or 0))
        else:
            rejected_cnt += 1

    ocr_hdr_lines: list[str] = []
    ocr_rows: list[str] = []
    if not valid_tables and deduped_lines:
        for ln in deduped_lines:
            if len(ln) <= 140:
                found = _detect_boq_concepts_in_text(ln)
                if len(found) >= 3 and bool(found & {"quantity", "unit", "rate"}):
                    if not re.search(r"\b(?:hsn/sac|taxable\s+value|cgst|sgst|igst)\b", ln, re.IGNORECASE):
                        ocr_hdr_lines.append(ln[:100])
            if _OCR_ITEM_ROW_RE.match(ln):
                nums = re.findall(r"\b\d+(?:,\d{3})*(?:\.\d+)?\b", ln)
                if len(nums) >= 2 or _BOQ_UNIT_TOKEN_RE.search(ln):
                    ocr_rows.append(ln[:120])

    form_sigs: dict[PageDocumentCategory, tuple[str, ...]] = {}
    for cat, patterns in _FORM_SIGNAL_PATTERNS.items():
        matched = [name for name, rx in patterns if rx.search(norm_text)]
        form_sigs[cat] = tuple(matched)

    neg_sigs = tuple(
        name for name, rx in _NEGATIVE_CONTEXT_PATTERNS if rx.search(norm_text) or rx.search(" ".join(heading_parts))
    )

    orientation = str(page.get("orientation")).lower() if page.get("orientation") else None
    image_cov = float(page.get("image_coverage") or 0.0)
    vec_count = int(page.get("vector_path_count") or 0)
    is_large = bool(pw_f and ph_f and max(pw_f, ph_f) >= large_format_pt)
    has_scale = bool(_SCALE_RE.search(raw_text))
    title_block_joined = " ".join(title_block_parts)
    has_strong_tb = bool(_STRONG_TITLE_BLOCK_RE.search(raw_text))
    has_weak_tb = bool(
        title_block_joined
        and (_WEAK_TITLE_BLOCK_LABEL_VALUE_RE.search(title_block_joined) or _WEAK_TITLE_BLOCK_RE.search(title_block_joined))
    )
    has_tb = has_strong_tb
    has_dwg_id = bool(_ANY_DWG_ID_RE.search(raw_text))

    # Strict drawing layout:
    # - Weak title-block metadata alone (drawn by / checked by / approved by / rev) NEVER qualifies.
    # - Vector paths alone on a portrait page NEVER qualify.
    # - Scale alone on a portrait text page with low vector count NEVER qualifies.
    is_landscape_or_large = (orientation == "landscape") or is_large
    has_strict_drawing = bool(
        has_dwg_id
        or has_strong_tb
        or (has_scale and (is_landscape_or_large or vec_count >= high_vector_count))
        or (is_landscape_or_large and vec_count >= high_vector_count)
    )

    return PageFeatures(
        page_number=pnum,
        status=status,
        raw_text=raw_text,
        normalized_text=norm_text,
        headings_text=" ".join(heading_parts).lower(),
        table_headers_text=" ".join(header_parts).lower(),
        title_block_text=title_block_joined.lower(),
        validated_tables=tuple(valid_tables),
        rejected_table_count=rejected_cnt,
        ocr_header_lines=tuple(ocr_hdr_lines),
        ocr_item_rows=tuple(ocr_rows),
        form_signals=form_sigs,
        negative_context_signals=neg_sigs,
        table_count=len(valid_tables),
        max_col_count=max_cols,
        max_row_count=max_rows,
        orientation=orientation,
        page_width_pt=pw_f,
        page_height_pt=ph_f,
        image_coverage=image_cov,
        vector_path_count=vec_count,
        has_scale_indicator=has_scale,
        has_strong_title_block=has_strong_tb,
        has_weak_title_block=has_weak_tb,
        has_title_block_indicator=has_tb,
        has_drawing_id=has_dwg_id,
        is_large_format=is_large,
        has_strict_drawing_layout=has_strict_drawing,
    )


def _find_rule_match(rule: SignalRule, features: PageFeatures) -> tuple[bool, str, str]:
    """Strict global channel matching: headings -> headings only; table_header -> validated tables only."""
    if rule.signal_type == "heading":
        channels = [("heading", features.headings_text)]
    elif rule.signal_type == "table_header":
        channels = [("table_header", features.table_headers_text)]
    elif rule.signal_type == "title_block":
        channels = [("title_block", features.title_block_text), ("heading", features.headings_text)]
    else:
        channels = [("text", features.normalized_text)]

    for src, haystack in channels:
        if not haystack:
            continue
        if rule.is_regex:
            target = features.raw_text if rule.signal_type in ("drawing_id", "standard") else haystack
            m = re.search(rule.pattern, target, re.IGNORECASE)
            if m:
                start = max(0, m.start() - 20)
                end = min(len(target), m.end() + 20)
                return True, src, target[start:end].strip()
        else:
            pat = rule.pattern.lower()
            if re.search(rf"(?<![a-z0-9]){re.escape(pat)}(?![a-z0-9])", haystack):
                return True, src, pat
    return False, "", ""


def _detect_boq_concepts_in_text(text: str) -> set[str]:
    return {concept for concept, rx in _BOQ_COL_CONCEPTS.items() if rx.search(text)}


def _is_boq_table_structure(table: dict[str, Any]) -> tuple[bool, str, str]:
    rows = table.get("rows") or []
    headers = [str(h or "").strip() for h in (table.get("headers") or []) if str(h or "").strip()]
    col_count = int(table.get("col_count") or len(headers) or 0)
    declared_row_count = int(table.get("row_count") or len(rows) or 0)
    data_rows = rows[1:] if (len(rows) > 1 and headers) else rows

    hdr_joined = " | ".join(headers)
    if re.search(
        r"\b(?:physical\s+requirement|name\s+of\s+the\s+deptt|work\s+order\s+no|"
        r"actual\s+date\s+of\s+completion|payment\s+received\s+so\s+far|"
        r"earnest\s+money|emd|tender\s+fee|name\s+of\s+work)\b",
        hdr_joined,
        re.IGNORECASE,
    ):
        return False, "", ""

    concepts = _detect_boq_concepts_in_text(hdr_joined)
    has_data_rows = (
        sum(1 for r in data_rows if isinstance(r, list) and sum(1 for c in r if str(c or "").strip()) >= 2) >= 1
        if rows
        else declared_row_count >= 2
    )
    if len(concepts) >= 3 and bool(concepts & {"quantity", "unit", "rate"}) and has_data_rows:
        if re.search(
            r"\b(?:hsn/sac|taxable\s+value|cgst|sgst|igst|unit\s+price|"
            r"quoted\s+amount|previous\s+certified|this\s+certificate)\b",
            hdr_joined,
            re.IGNORECASE,
        ):
            return False, "", ""
        row_info = len(data_rows) if rows else max(0, declared_row_count - 1)
        return True, "structured_boq_table", f"concepts={sorted(concepts)}, rows={row_info}"

    if not headers and col_count >= 4 and len(rows) >= 2:
        numbered_numeric_rows = 0
        for r in rows:
            if not isinstance(r, list) or len(r) < 4:
                continue
            first = str(r[0] or "").strip()
            if not _ITEM_NUM_CELL_RE.match(first):
                continue
            numeric_cells = sum(1 for c in r[1:] if _NUMERIC_CELL_RE.match(str(c or "").strip()))
            if numeric_cells >= 2:
                numbered_numeric_rows += 1
        if numbered_numeric_rows >= 2:
            return True, "structured_boq_continuation", f"cols={col_count}, item_rows={numbered_numeric_rows}"

    return False, "", ""


def _analyze_boq_page(features: PageFeatures) -> tuple[str | None, list[dict[str, Any]], bool]:
    """Return ``(boq_subtype, structural_evidence, is_mixed_purpose_preamble)``."""
    for tbl in features.validated_tables:
        ok, rule_name, excerpt = _is_boq_table_structure(tbl)
        if ok:
            return (
                "BOQ_SCHEDULE",
                [
                    {
                        "category": PageDocumentCategory.BOQ.value,
                        "rule": rule_name,
                        "signal_type": "table_structure",
                        "source": "table_structure",
                        "weight": 6.0,
                        "excerpt": excerpt,
                    }
                ],
                False,
            )

    if not features.validated_tables:
        if features.ocr_header_lines and len(features.ocr_item_rows) >= 1:
            return (
                "BOQ_SCHEDULE",
                [
                    {
                        "category": PageDocumentCategory.BOQ.value,
                        "rule": "ocr_boq_header_and_rows",
                        "signal_type": "ocr_table_pattern",
                        "source": "ocr_header_line",
                        "weight": 5.5,
                        "excerpt": f"hdr={features.ocr_header_lines[0]!r}, item_rows={len(features.ocr_item_rows)}",
                    }
                ],
                False,
            )
        if len(features.ocr_item_rows) >= 3 and any(_BOQ_UNIT_TOKEN_RE.search(ln) for ln in features.ocr_item_rows):
            return (
                "BOQ_SCHEDULE",
                [
                    {
                        "category": PageDocumentCategory.BOQ.value,
                        "rule": "ocr_boq_repeated_item_rows",
                        "signal_type": "ocr_table_pattern",
                        "source": "ocr_item_row",
                        "weight": 5.5,
                        "excerpt": f"item_rows={len(features.ocr_item_rows)}",
                    }
                ],
                False,
            )

    has_non_boq_tender_heading = bool(_NON_BOQ_TENDER_HEADING_RE.search(features.headings_text))
    # Only treat competing section headings (not prose "read in conjunction with Instructions to Tenderers")
    # as mixed-purpose pages.
    has_mixed_section_heading = bool(_MIXED_SECTION_HEADING_RE.search(features.headings_text))
    has_boq_heading = bool(_BOQ_STANDALONE_HEADING_RE.search(features.headings_text))
    has_boq_prose_ref = bool(
        _BOQ_STANDALONE_HEADING_RE.search(features.normalized_text)
        or re.search(r"\bboq\b", features.normalized_text)
    )

    if has_boq_heading and not has_non_boq_tender_heading:
        if _BOQ_PREAMBLE_RE.search(features.headings_text) or _BOQ_PREAMBLE_PROSE_RE.search(features.normalized_text):
            return (
                "BOQ_PREAMBLE",
                [
                    {
                        "category": PageDocumentCategory.BOQ.value,
                        "rule": "boq_standalone_preamble",
                        "signal_type": "heading",
                        "source": "heading",
                        "weight": 5.0,
                        "excerpt": "mixed BOQ preamble" if has_mixed_section_heading else "standalone BOQ preamble",
                    }
                ],
                has_mixed_section_heading,
            )

    if has_boq_prose_ref and len(features.normalized_text.split()) > 4:
        return "BOQ_REFERENCE", [], False

    return None, [], False


def _has_strong_heading(cat: PageDocumentCategory, evidence: list[dict[str, Any]], headings_text: str = "") -> bool:
    for e in evidence:
        if e["category"] != cat.value or e["signal_type"] != "heading" or float(e["weight"]) < 3.0:
            continue
        # Ignore numbered contract clause titles (e.g. "36.0 Certificate of Payment").
        if headings_text and re.search(rf"\b\d+\.\d*\s+{re.escape(str(e['excerpt']))}", headings_text, re.IGNORECASE):
            continue
        return True
    return False


def classify_page(
    page: dict[str, Any],
    *,
    config: ClassifierConfig | None = None,
) -> dict[str, Any]:
    """Classify one retained Phase 7B page record using shared evidence channels and policies."""
    cfg = config or ClassifierConfig()
    features = extract_page_features(
        page,
        large_format_pt=cfg.large_format_pt,
        high_vector_count=cfg.high_vector_count,
    )

    channel_summary = {
        "validated_tables": len(features.validated_tables),
        "rejected_tables": features.rejected_table_count,
        "ocr_header_lines": len(features.ocr_header_lines),
        "ocr_item_rows": len(features.ocr_item_rows),
        "strict_drawing_layout": features.has_strict_drawing_layout,
        "strong_title_block": features.has_strong_title_block,
        "weak_title_block": features.has_weak_title_block,
        "drawing_id": features.has_drawing_id,
        "scale_indicator": features.has_scale_indicator,
        "negative_context_signals": list(features.negative_context_signals),
    }

    if features.status == "skipped_empty" or (
        not features.normalized_text
        and features.table_count == 0
        and features.vector_path_count == 0
    ):
        return {
            "page_number": features.page_number,
            "predicted_category": PageDocumentCategory.UNKNOWN.value,
            "boq_subtype": None,
            "raw_score": 0.0,
            "score_is_calibrated": False,
            "runner_up_category": None,
            "runner_up_score": 0.0,
            "evidence": [],
            "classifier_version": cfg.classifier_version,
            "review_status": "auto" if features.status == "skipped_empty" else "needs_review",
            "classification_method": CLASSIFICATION_METHOD,
            "decision_reason": "empty_page",
            "evidence_channels_summary": channel_summary,
            "category_scores": {c.value: 0.0 for c in TARGET_CATEGORIES},
        }

    boq_subtype, boq_structural_ev, boq_mixed_preamble = _analyze_boq_page(features)

    # Mixed-purpose BOQ preamble page -> explicit NEEDS_REVIEW with BOQ_PREAMBLE preserved.
    if boq_subtype == "BOQ_PREAMBLE" and boq_mixed_preamble:
        return {
            "page_number": features.page_number,
            "predicted_category": PageDocumentCategory.NEEDS_REVIEW.value,
            "boq_subtype": "BOQ_PREAMBLE",
            "raw_score": 9.5,
            "score_is_calibrated": False,
            "runner_up_category": PageDocumentCategory.BOQ.value,
            "runner_up_score": 0.0,
            "evidence": [
                *boq_structural_ev,
                {
                    "category": PageDocumentCategory.BOQ.value,
                    "rule": "mixed_purpose_competing_section",
                    "signal_type": "negative_context",
                    "source": "heading",
                    "weight": 0.0,
                    "excerpt": "BOQ preamble shares page with unrelated tender/login section",
                },
            ],
            "classifier_version": cfg.classifier_version,
            "review_status": "needs_review",
            "classification_method": CLASSIFICATION_METHOD,
            "decision_reason": "mixed_purpose_boq_preamble",
            "evidence_channels_summary": channel_summary,
            "category_scores": {c.value: (9.5 if c is PageDocumentCategory.BOQ else 0.0) for c in TARGET_CATEGORIES},
        }

    category_scores: dict[PageDocumentCategory, float] = {}
    category_evidence: dict[PageDocumentCategory, list[dict[str, Any]]] = {}
    distinct_signal_counts: dict[PageDocumentCategory, int] = {}

    is_tabular_layout = features.table_count >= 1 and features.max_col_count >= 4

    for cat in TARGET_CATEGORIES:
        pol = cfg.policies.get(cat, CategoryPolicy())
        score = 0.0
        ev: list[dict[str, Any]] = []
        sig_count = 0

        ordered_rules = sorted(
            cfg.rules.get(cat, ()),
            key=lambda r: (0 if r.is_regex else -len(r.pattern), -r.weight),
        )
        matched_phrases: list[str] = []
        matched_groups: set[str] = set()
        for rule in ordered_rules:
            if rule.signal_group and rule.signal_group in matched_groups:
                continue
            matched, src, excerpt = _find_rule_match(rule, features)
            if not matched:
                continue
            if not rule.is_regex:
                pat_l = rule.pattern.lower()
                if any(pat_l in prev for prev in matched_phrases):
                    continue
                matched_phrases.append(pat_l)
            if rule.signal_group:
                matched_groups.add(rule.signal_group)
            score += rule.weight
            sig_count += 1
            ev.append(
                {
                    "category": cat.value,
                    "rule": rule.name,
                    "signal_type": rule.signal_type,
                    "source": src,
                    "weight": rule.weight,
                    "excerpt": excerpt,
                }
            )

        # Attach structural BOQ signals / suppress prose BOQ references.
        if cat is PageDocumentCategory.BOQ:
            if boq_structural_ev:
                for sev in boq_structural_ev:
                    score += float(sev["weight"])
                    sig_count += 1
                    ev.append(sev)
                if boq_subtype in ("BOQ_PREAMBLE", "BOQ_SCHEDULE") and sig_count < cfg.min_distinct_signals:
                    sig_count = cfg.min_distinct_signals
            elif boq_subtype == "BOQ_REFERENCE":
                ev.append(
                    {
                        "category": cat.value,
                        "rule": "boq_reference_only",
                        "signal_type": "reference",
                        "source": "text",
                        "weight": 0.0,
                        "excerpt": "BOQ referenced without standalone preamble or schedule structure",
                    }
                )
                score = min(score, max(0.0, cfg.min_category_score - 1.5))
                sig_count = min(sig_count, 1)

        # Declarative CategoryPolicy gates (single shared engine).
        form_hits = features.form_signals.get(cat, ())
        has_strong_hdr = _has_strong_heading(cat, ev, features.headings_text)
        if pol.require_form_or_heading and sig_count >= 1:
            has_valid_form = len(form_hits) >= pol.min_form_signals
            has_valid_tbl = is_tabular_layout and features.table_count >= 1 and cat is PageDocumentCategory.QUOTATION
            if not (has_valid_form or has_strong_hdr or has_valid_tbl):
                # Prose mentions without actual form fields or genuine heading are gated down.
                score = min(score, max(0.0, cfg.min_category_score - 1.5))
                sig_count = min(sig_count, 1)
                ev.append(
                    {
                        "category": cat.value,
                        "rule": "missing_form_or_heading_structure",
                        "signal_type": "policy_gate",
                        "source": "policy",
                        "weight": 0.0,
                        "excerpt": f"form_hits={list(form_hits)}, strong_heading={has_strong_hdr}",
                    }
                )
            elif features.negative_context_signals and not (has_valid_form or has_strong_hdr):
                score = min(score, max(0.0, cfg.min_category_score - 1.5))
                sig_count = min(sig_count, 1)

        if pol.require_drawing_signal and sig_count >= 1:
            if not features.has_strict_drawing_layout:
                # Prose mentioning "electrical" / "mechanical" / "plumbing" with no drawing signals.
                score = min(score, max(0.0, cfg.min_category_score - 1.5))
                sig_count = min(sig_count, 1)
                ev.append(
                    {
                        "category": cat.value,
                        "rule": "missing_drawing_signals",
                        "signal_type": "policy_gate",
                        "source": "policy",
                        "weight": 0.0,
                        "excerpt": (
                            f"orientation={features.orientation}, scale={features.has_scale_indicator}, "
                            f"title_block={features.has_title_block_indicator}, dwg_id={features.has_drawing_id}"
                        ),
                    }
                )

        # Strict layout bonuses (never fire on bogus tables or portrait border vectors).
        if pol.layout_mode == "drawing" and sig_count >= 1 and features.has_strict_drawing_layout:
            score += cfg.drawing_layout_bonus
            ev.append(
                {
                    "category": cat.value,
                    "rule": "layout_drawing_corroboration",
                    "signal_type": "layout",
                    "source": "layout",
                    "weight": cfg.drawing_layout_bonus,
                    "excerpt": (
                        f"orientation={features.orientation}, vectors={features.vector_path_count}, "
                        f"scale={features.has_scale_indicator}, title_block={features.has_title_block_indicator}, "
                        f"dwg_id={features.has_drawing_id}"
                    ),
                }
            )
        elif pol.layout_mode == "tabular" and sig_count >= 1 and is_tabular_layout:
            if cat is not PageDocumentCategory.BOQ or boq_subtype == "BOQ_SCHEDULE":
                score += cfg.tabular_layout_bonus
                ev.append(
                    {
                        "category": cat.value,
                        "rule": "layout_tabular_corroboration",
                        "signal_type": "layout",
                        "source": "layout",
                        "weight": cfg.tabular_layout_bonus,
                        "excerpt": f"tables={features.table_count}, max_cols={features.max_col_count}",
                    }
                )

        category_scores[cat] = round(score, 3)
        category_evidence[cat] = ev
        distinct_signal_counts[cat] = sig_count

    ranked = sorted(
        TARGET_CATEGORIES,
        key=lambda c: (-category_scores[c], -distinct_signal_counts[c], c.value),
    )
    top_cat = ranked[0]
    runner_up_cat = ranked[1]
    top_score = category_scores[top_cat]
    runner_score = category_scores[runner_up_cat]
    top_signals = distinct_signal_counts[top_cat]
    scores_dump = {c.value: category_scores[c] for c in TARGET_CATEGORIES}

    if top_score < cfg.min_category_score:
        return {
            "page_number": features.page_number,
            "predicted_category": PageDocumentCategory.UNKNOWN.value,
            "boq_subtype": boq_subtype,
            "raw_score": top_score,
            "score_is_calibrated": False,
            "runner_up_category": top_cat.value if top_score > 0 else None,
            "runner_up_score": runner_score,
            "evidence": category_evidence[top_cat],
            "classifier_version": cfg.classifier_version,
            "review_status": "needs_review",
            "classification_method": CLASSIFICATION_METHOD,
            "decision_reason": "insufficient_evidence",
            "evidence_channels_summary": channel_summary,
            "category_scores": scores_dump,
        }

    if top_signals < cfg.min_distinct_signals:
        return {
            "page_number": features.page_number,
            "predicted_category": PageDocumentCategory.UNKNOWN.value,
            "boq_subtype": boq_subtype,
            "raw_score": top_score,
            "score_is_calibrated": False,
            "runner_up_category": top_cat.value,
            "runner_up_score": runner_score,
            "evidence": category_evidence[top_cat],
            "classifier_version": cfg.classifier_version,
            "review_status": "needs_review",
            "classification_method": CLASSIFICATION_METHOD,
            "decision_reason": "single_signal_only",
            "evidence_channels_summary": channel_summary,
            "category_scores": scores_dump,
        }

    conflict_floor = cfg.min_category_score * cfg.runner_up_conflict_factor
    margin = top_score - runner_score
    ratio = (runner_score / top_score) if top_score > 0 else 0.0
    if runner_score >= cfg.strong_conflict_score or (
        runner_score >= conflict_floor and (margin < cfg.ambiguity_margin or ratio >= cfg.ambiguity_ratio)
    ):
        combined_ev = list(category_evidence[top_cat]) + list(category_evidence[runner_up_cat])
        return {
            "page_number": features.page_number,
            "predicted_category": PageDocumentCategory.NEEDS_REVIEW.value,
            "boq_subtype": boq_subtype,
            "raw_score": top_score,
            "score_is_calibrated": False,
            "runner_up_category": runner_up_cat.value,
            "runner_up_score": runner_score,
            "evidence": combined_ev,
            "classifier_version": cfg.classifier_version,
            "review_status": "needs_review",
            "classification_method": CLASSIFICATION_METHOD,
            "decision_reason": "ambiguous_overlapping_evidence",
            "evidence_channels_summary": channel_summary,
            "category_scores": scores_dump,
        }

    top_pol = cfg.policies.get(top_cat, CategoryPolicy())
    if (
        top_pol.require_drawing_signal
        and features.has_strict_drawing_layout
        and features.negative_context_signals
    ):
        conflict_ev = list(category_evidence[top_cat]) + [
            {
                "category": top_cat.value,
                "rule": "drawing_contract_context_conflict",
                "signal_type": "negative_context",
                "source": "policy",
                "weight": 0.0,
                "excerpt": f"negative_context_signals={list(features.negative_context_signals)}",
            }
        ]
        return {
            "page_number": features.page_number,
            "predicted_category": PageDocumentCategory.NEEDS_REVIEW.value,
            "boq_subtype": boq_subtype,
            "raw_score": top_score,
            "score_is_calibrated": False,
            "runner_up_category": top_cat.value,
            "runner_up_score": runner_score,
            "evidence": conflict_ev,
            "classifier_version": cfg.classifier_version,
            "review_status": "needs_review",
            "classification_method": CLASSIFICATION_METHOD,
            "decision_reason": "drawing_conflicts_with_contract_context",
            "evidence_channels_summary": channel_summary,
            "category_scores": scores_dump,
        }

    return {
        "page_number": features.page_number,
        "predicted_category": top_cat.value,
        "boq_subtype": boq_subtype,
        "raw_score": top_score,
        "score_is_calibrated": False,
        "runner_up_category": runner_up_cat.value if runner_score > 0 else None,
        "runner_up_score": runner_score,
        "evidence": category_evidence[top_cat],
        "classifier_version": cfg.classifier_version,
        "review_status": "auto",
        "classification_method": CLASSIFICATION_METHOD,
        "decision_reason": "rules_threshold_met",
        "evidence_channels_summary": channel_summary,
        "category_scores": scores_dump,
    }


def classify_document_pages(
    pages: list[dict[str, Any]],
    *,
    config: ClassifierConfig | None = None,
) -> list[dict[str, Any]]:
    """Classify every page record in order using shared evidence channels and category policies."""
    return [classify_page(p, config=config) for p in pages]
