/**
 * Pure, testable formatting and normalization helpers for the general-purpose
 * Document Intelligence Viewer (Phase 8C.1).
 *
 * Non-destructive: never mutates backend records or API payloads.
 */

export function normalizeTablesPayload(tablesJson) {
  if (!tablesJson) return []
  if (Array.isArray(tablesJson)) {
    return tablesJson.filter((t) => t && typeof t === 'object')
  }
  if (typeof tablesJson === 'object') {
    if (Array.isArray(tablesJson.tables)) {
      return tablesJson.tables.filter((t) => t && typeof t === 'object')
    }
    if (Array.isArray(tablesJson.items) && tablesJson.items.length > 0) {
      const sample = tablesJson.items[0]
      if (sample && typeof sample === 'object') {
        const headers = Object.keys(sample).filter((k) => k !== 'provenance')
        const rows = tablesJson.items.map((it) => headers.map((h) => it?.[h]))
        return [{ headers, rows, caption: 'Extracted items' }]
      }
    }
  }
  return []
}

function normCell(val) {
  if (val === null || val === undefined) return ''
  return String(val).replace(/\s+/g, ' ').trim().toLowerCase()
}

/**
 * Remove a leading body row only when it exactly duplicates ``headers`` cell-for-cell.
 * Fixes Docling tables that emit the header row in both ``headers`` and ``rows[0]``.
 */
export function dedupeLeadingHeaderRow(headers, rows) {
  const safeHeaders = Array.isArray(headers) ? headers : []
  const safeRows = Array.isArray(rows) ? rows : []
  if (safeHeaders.length === 0 || safeRows.length === 0) return safeRows
  const hasAnyHeader = safeHeaders.some((h) => normCell(h) !== '')
  if (!hasAnyHeader) return safeRows
  const firstRow = safeRows[0]
  if (!Array.isArray(firstRow) || firstRow.length !== safeHeaders.length) return safeRows
  const isExactDup = safeHeaders.every((h, idx) => normCell(h) === normCell(firstRow[idx]))
  return isExactDup ? safeRows.slice(1) : safeRows
}

/**
 * Format page-level extraction confidence honestly:
 * - Digital text extraction has no OCR confidence -> explicit non-OCR message.
 * - OCR pages display recognition percentage (never labeled as classification confidence).
 */
export function formatExtractionConfidenceDisplay(extractionMethod, confidence) {
  if (typeof confidence === 'number' && Number.isFinite(confidence)) {
    return `${(confidence * 100).toFixed(1)}%`
  }
  if (extractionMethod === 'digital_text') {
    return 'Not applicable — digital text extraction'
  }
  return 'Unavailable'
}

/**
 * Explain clearly why no extracted page data is displayed (never show a blank/ambiguous panel).
 */
export function describeEmptyPageState({
  processingStatus,
  jobStatus,
  outcomeCode,
  errorCode,
  attempts,
  maxAttempts,
} = {}) {
  const outcome = typeof outcomeCode === 'string' ? outcomeCode.toUpperCase() : ''

  if (jobStatus === 'queued' || jobStatus === 'processing') {
    const attemptInfo =
      typeof attempts === 'number' && typeof maxAttempts === 'number' && maxAttempts > 0
        ? ` (attempt ${attempts}/${maxAttempts})`
        : ''
    return {
      title: 'Waiting for document processing.',
      description:
        jobStatus === 'processing'
          ? `The standalone document worker is currently extracting this document${attemptInfo}. Extracted text and tables will appear once processing finishes.`
          : 'This document is queued for the standalone document worker. Extracted text and tables will appear once processing finishes.',
    }
  }

  if (jobStatus === 'failed' || processingStatus === 'failed') {
    if (outcome === 'NO_EXTRACTABLE_TEXT' || outcome === 'OCR_NO_READABLE_TEXT') {
      return {
        title: 'No extractable text found',
        description: `Processing completed (${outcome}), but no readable text could be recovered from this document.`,
      }
    }
    const errPart = errorCode ? ` Error code: ${errorCode}.` : ''
    const retryPart =
      typeof attempts === 'number' && typeof maxAttempts === 'number' && maxAttempts > 0
        ? ` Attempts used: ${attempts}/${maxAttempts}.`
        : ''
    return {
      title: 'Document processing failed',
      description: `Extraction could not complete.${errPart}${retryPart} Inspect job details or re-upload if the file is unreadable.`,
    }
  }

  if (processingStatus === 'pending') {
    return {
      title: 'Waiting for document processing.',
      description:
        'This document version has not finished processing yet. Extracted text and tables will appear once the standalone worker completes extraction.',
    }
  }

  if (outcome === 'NO_EXTRACTABLE_TEXT' || outcome === 'OCR_NO_READABLE_TEXT') {
    return {
      title: 'No extractable text found',
      description: `Extraction completed (${outcome}), but no readable text was recovered from this document.`,
    }
  }

  return {
    title: 'No extracted page data available',
    description: 'This document version contains no stored extracted pages.',
  }
}
