export const MAX_DOCUMENT_UPLOAD_BYTES = 50 * 1024 * 1024 // 50 MB (matches backend default)

export const DOCUMENT_CATEGORIES = [
  { value: 'boq', label: 'BOQ' },
  { value: 'specification', label: 'Specification' },
  { value: 'contract', label: 'Contract' },
  { value: 'purchase_order', label: 'Purchase order' },
  { value: 'delivery_note', label: 'Delivery note' },
  { value: 'inspection_report', label: 'Inspection report' },
  { value: 'drawing', label: 'Drawing' },
  { value: 'method_statement', label: 'Method statement' },
  { value: 'safety', label: 'Safety' },
  { value: 'other', label: 'Other' },
]

export const DOCUMENT_STATUS_OPTIONS = [
  { value: 'pending', label: 'Pending' },
  { value: 'ready', label: 'Ready' },
  { value: 'partial', label: 'Partial' },
  { value: 'failed', label: 'Failed' },
]

export const LINE_ITEM_CORRECTION_FIELDS = [
  { name: 'description', label: 'Description', kind: 'text', maxLength: 4000 },
  { name: 'grade', label: 'Grade', kind: 'text', maxLength: 255 },
  { name: 'unit', label: 'Unit', kind: 'text', maxLength: 64 },
  { name: 'quantity', label: 'Quantity', kind: 'decimal', maxIntDigits: 12, maxScale: 6, max: null },
  { name: 'rate', label: 'Rate', kind: 'decimal', maxIntDigits: 14, maxScale: 4, max: null },
  { name: 'amount', label: 'Amount', kind: 'decimal', maxIntDigits: 16, maxScale: 2, max: null },
]

export const SUMMARY_CORRECTION_FIELDS = [
  { name: 'subtotal', label: 'Subtotal', kind: 'decimal', maxIntDigits: 16, maxScale: 2, max: null },
  { name: 'gst_rate_pct', label: 'GST Rate (%)', kind: 'decimal', maxIntDigits: 3, maxScale: 3, max: '100' },
  { name: 'gst_amount', label: 'GST Amount', kind: 'decimal', maxIntDigits: 16, maxScale: 2, max: null },
  { name: 'grand_total', label: 'Grand Total', kind: 'decimal', maxIntDigits: 16, maxScale: 2, max: null },
]

const DECIMAL_STR_RE = /^\d+(?:\.\d+)?$/

export function formatCategoryLabel(category) {
  const match = DOCUMENT_CATEGORIES.find((c) => c.value === category)
  return match ? match.label : String(category || 'Other')
}

export function deriveDocumentTitle(filename) {
  if (typeof filename !== 'string') return ''
  return filename.trim().replace(/\.pdf$/i, '').trim().slice(0, 255)
}

export function generateIdempotencyKey() {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return `doc-${globalThis.crypto.randomUUID()}`
  }
  return `doc-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`
}

export function formatFileSize(bytes) {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

export function validatePdfFile(file, { maxSizeBytes = MAX_DOCUMENT_UPLOAD_BYTES } = {}) {
  if (!file || typeof file.name !== 'string') {
    return { valid: false, error: 'Please select a PDF file.' }
  }
  const name = file.name.trim()
  if (!name || name.includes('..') || name.includes('/') || name.includes('\\')) {
    return { valid: false, error: 'Invalid filename. Rename the file and try again.' }
  }
  if (!name.toLowerCase().endsWith('.pdf')) {
    return { valid: false, error: 'Only PDF files (.pdf) are supported.' }
  }
  if (file.type && file.type.split(';')[0].trim().toLowerCase() !== 'application/pdf') {
    return { valid: false, error: 'Only application/pdf files are supported.' }
  }
  if (typeof file.size !== 'number' || file.size <= 0) {
    return { valid: false, error: 'The selected PDF file is empty.' }
  }
  if (file.size > maxSizeBytes) {
    return {
      valid: false,
      error: `File size (${formatFileSize(file.size)}) exceeds the ${formatFileSize(maxSizeBytes)} limit.`,
    }
  }
  return { valid: true, error: '' }
}

/**
 * Pure string comparison of two non-negative decimal strings (no Number() float math).
 * Returns -1 if a < b, 0 if equal, 1 if a > b.
 */
function compareDecimalStrings(a, b) {
  const [aiRaw, afRaw = ''] = a.split('.')
  const [biRaw, bfRaw = ''] = b.split('.')
  const ai = aiRaw.replace(/^0+/, '') || '0'
  const bi = biRaw.replace(/^0+/, '') || '0'
  if (ai.length !== bi.length) return ai.length < bi.length ? -1 : 1
  if (ai !== bi) return ai < bi ? -1 : 1
  const maxFrac = Math.max(afRaw.length, bfRaw.length)
  const af = afRaw.padEnd(maxFrac, '0')
  const bf = bfRaw.padEnd(maxFrac, '0')
  if (af === bf) return 0
  return af < bf ? -1 : 1
}

/**
 * Strictly validate a decimal string without converting via JS Number().
 */
export function validateDecimalInput(raw, { maxIntDigits = 16, maxScale = 6, max = null, label = 'Value' } = {}) {
  if (typeof raw !== 'string') {
    return { valid: false, value: '', error: `${label} must be entered as a decimal string.` }
  }
  const trimmed = raw.trim()
  if (!trimmed) {
    return { valid: false, value: '', error: `${label} is required.` }
  }
  if (/^(nan|inf|-inf|\+inf|infinity|-infinity|\+infinity)$/i.test(trimmed)) {
    return { valid: false, value: '', error: `${label} must be a finite decimal (NaN/Infinity rejected).` }
  }
  if (trimmed.startsWith('-')) {
    return { valid: false, value: '', error: `${label} must be >= 0.` }
  }
  if (!DECIMAL_STR_RE.test(trimmed)) {
    return { valid: false, value: '', error: `${label} must be a plain non-negative decimal (digits and optional decimal point).` }
  }
  const [intPart, fracPart = ''] = trimmed.split('.')
  const normalizedInt = intPart.replace(/^0+/, '') || '0'
  if (normalizedInt.length > maxIntDigits) {
    return { valid: false, value: '', error: `${label} exceeds ${maxIntDigits} integer digits.` }
  }
  if (fracPart.length > maxScale) {
    return { valid: false, value: '', error: `${label} allows at most ${maxScale} decimal places.` }
  }
  if (max !== null && compareDecimalStrings(trimmed, String(max)) > 0) {
    return { valid: false, value: '', error: `${label} must be <= ${max}.` }
  }
  return { valid: true, value: trimmed, error: '' }
}

export function formatExactDecimal(value, fallback = '—') {
  if (value === null || value === undefined || value === '') return fallback
  return String(value)
}

export function isTerminalDocumentJobStatus(status) {
  return status === 'succeeded' || status === 'failed'
}

/**
 * Derive honest UI status badge from job status, version status, and outcome_code.
 * Never infers extraction success from job status `succeeded` alone.
 */
export function classifyDocumentOutcome({ jobStatus, processingStatus, outcomeCode, errorCode, attempts = 0, maxAttempts = 0 } = {}) {
  const code = typeof outcomeCode === 'string' ? outcomeCode.toUpperCase() : ''

  if (jobStatus === 'queued') {
    if (errorCode) {
      return {
        label: attempts > 0 && maxAttempts > 0 ? `Retry queued (${attempts}/${maxAttempts})` : 'Retry queued',
        tone: 'warn',
        detail: `Recoverable error (${errorCode}) — awaiting worker retry.`,
        terminal: false,
      }
    }
    return {
      label: 'Queued',
      tone: 'neutral',
      detail: 'Awaiting standalone document worker.',
      terminal: false,
    }
  }

  if (jobStatus === 'processing') {
    return {
      label: maxAttempts > 0 ? `Processing (${attempts}/${maxAttempts})` : 'Processing',
      tone: 'info',
      detail: 'Extraction worker is processing this PDF.',
      terminal: false,
    }
  }

  if (code === 'BOQ_EXTRACTED') {
    return {
      label: 'BOQ extracted',
      tone: 'accent',
      detail: 'BOQ items extracted and ready for human review.',
      terminal: true,
    }
  }

  if (code === 'BOQ_NOT_DETECTED') {
    return {
      label: 'BOQ not detected',
      tone: 'warn',
      detail: 'Readable text/tables were found, but no BOQ line items were detected.',
      terminal: true,
    }
  }

  if (code === 'OCR_NO_READABLE_TEXT') {
    return {
      label: 'No readable OCR text',
      tone: 'danger',
      detail: 'OCR completed with zero readable text regions.',
      terminal: true,
    }
  }

  if (code === 'NO_EXTRACTABLE_TEXT') {
    return {
      label: 'No extractable text',
      tone: 'danger',
      detail: 'Digital PDF contained no extractable text or table content.',
      terminal: true,
    }
  }

  if (code === 'PARTIAL_EXTRACTION' || processingStatus === 'partial') {
    return {
      label: 'Partial extraction',
      tone: 'warn',
      detail: 'Some pages failed or were skipped; review extracted pages carefully.',
      terminal: true,
    }
  }

  if (code === 'UNSUPPORTED_MIXED_DOCUMENT') {
    return {
      label: 'Unsupported mixed PDF',
      tone: 'danger',
      detail: 'Mixed digital and scanned pages are not supported in this version.',
      terminal: true,
    }
  }

  if (code === 'BLANK_DOCUMENT') {
    return {
      label: 'Blank document',
      tone: 'danger',
      detail: 'Uploaded PDF contains no pages or content.',
      terminal: true,
    }
  }

  if (jobStatus === 'failed' || processingStatus === 'failed') {
    return {
      label: errorCode ? `Failed (${errorCode})` : 'Extraction failed',
      tone: 'danger',
      detail: errorCode
        ? `Terminal failure: ${errorCode}.`
        : 'Document extraction failed.',
      terminal: true,
    }
  }

  if (processingStatus === 'ready') {
    return {
      label: 'Processed',
      tone: 'accent',
      detail: 'Document processing completed.',
      terminal: true,
    }
  }

  return {
    label: 'Pending',
    tone: 'neutral',
    detail: 'Waiting for processing.',
    terminal: false,
  }
}

export function reviewStatusMeta(status) {
  switch (status) {
    case 'approved':
      return { label: 'Approved', tone: 'accent' }
    case 'rejected':
      return { label: 'Rejected', tone: 'danger' }
    case 'under_review':
      return { label: 'Under review', tone: 'info' }
    case 'extracted':
    default:
      return { label: 'Extracted', tone: 'neutral' }
  }
}

export function reconciliationMeta(status) {
  switch (status) {
    case 'matched':
      return { label: 'Matched', tone: 'accent' }
    case 'mismatched':
      return { label: 'Mismatch', tone: 'danger' }
    case 'incomplete':
      return { label: 'Incomplete', tone: 'warn' }
    case 'not_applicable':
    default:
      return { label: 'N/A', tone: 'neutral' }
  }
}

export function formatReviewEventType(eventType) {
  switch (eventType) {
    case 'start_review':
      return 'Started review'
    case 'field_corrected':
      return 'Field corrected'
    case 'item_approved':
      return 'Line item approved'
    case 'item_rejected':
      return 'Line item rejected'
    case 'extraction_approved':
      return 'Extraction approved'
    case 'extraction_rejected':
      return 'Extraction rejected'
    default:
      return String(eventType || 'Event')
  }
}

export function deriveBoqReviewPermissions({ extraction, items = [], summary = null, readOnly = false } = {}) {
  const status = extraction?.review_status || 'extracted'
  const isFinal = status === 'approved' || status === 'rejected'
  const underReview = status === 'under_review'
  const allItemsApproved = items.every((item) => item.review_status === 'approved')
  const summaryApproved = !summary || summary.review_status === 'approved'
  return {
    canStartReview: !readOnly && status === 'extracted',
    canCorrectItem: !readOnly && underReview,
    canApproveItem: !readOnly && underReview,
    canCorrectSummary: !readOnly && underReview && Boolean(summary) && summary.review_status === 'under_review',
    canApproveSummary: !readOnly && underReview && Boolean(summary) && summary.review_status === 'under_review',
    canApproveExtraction: !readOnly && underReview && allItemsApproved && summaryApproved,
    canRejectExtraction: !readOnly && underReview,
    isFinal,
    allItemsApproved,
    summaryApproved,
  }
}

export function formatDocumentApiError(err, fallback = 'Request failed.') {
  if (!err) return fallback
  if (err.status === 401) return 'Your session has expired. Please sign in again.'
  if (err.status === 403) return err.message || 'You do not have permission to perform this action.'
  if (err.status === 404) return err.message || 'The requested document or BOQ resource was not found.'
  if (err.status === 409) return err.message || 'Conflict: the record state changed or violates review rules.'
  if (err.status === 413) return err.message || 'The PDF file exceeds the upload size limit.'
  return err.message || fallback
}

/**
 * Sequential, non-overlapping document processing job poller.
 * Stops cleanly on terminal status (`succeeded`/`failed`), 401/403/404, or dispose().
 */
export function createDocumentJobPoller({
  documentId,
  jobId,
  fetchJob,
  intervalMs = 4000,
  onUpdate,
  onComplete,
  onError,
} = {}) {
  let disposed = false
  let timerId = null
  let activeController = null

  function dispose() {
    disposed = true
    if (timerId !== null) {
      clearTimeout(timerId)
      timerId = null
    }
    if (activeController) {
      activeController.abort()
      activeController = null
    }
  }

  async function tick() {
    if (disposed || !documentId || !jobId || typeof fetchJob !== 'function') return
    const controller = new AbortController()
    activeController = controller
    try {
      const job = await fetchJob(documentId, jobId, { signal: controller.signal })
      if (disposed || controller.signal.aborted) return
      onUpdate?.(job)
      if (isTerminalDocumentJobStatus(job?.status)) {
        onComplete?.(job)
        return
      }
      timerId = setTimeout(tick, intervalMs)
    } catch (err) {
      if (disposed || err?.name === 'AbortError') return
      onError?.(err)
      if (err?.status === 401 || err?.status === 403 || err?.status === 404) return
      timerId = setTimeout(tick, intervalMs)
    } finally {
      if (activeController === controller) activeController = null
    }
  }

  if (documentId && jobId && typeof fetchJob === 'function') {
    timerId = setTimeout(tick, intervalMs)
  }

  return { dispose, pollNow: tick }
}
