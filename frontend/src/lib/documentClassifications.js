/**
 * Pure helpers for Phase 8E.3 Page Classification & Human Review UI.
 * Matches backend ``PageDocumentCategory`` taxonomy verbatim.
 */

export const UNCALIBRATED_SCORE_NOTE =
  'Raw score is an uncalibrated evidence score, not a probability.'

export const PAGE_DOCUMENT_CATEGORIES = [
  'BOQ',
  'INVOICE',
  'PAYMENT_CERTIFICATE',
  'QUOTATION',
  'ARCHITECTURAL',
  'STRUCTURAL',
  'MEP',
  'SPECIFICATION',
  'UNKNOWN',
  'NEEDS_REVIEW',
]

export function isValidPageCategory(category) {
  return typeof category === 'string' && PAGE_DOCUMENT_CATEGORIES.includes(category)
}

export function formatPageCategoryLabel(category) {
  return String(category || 'UNKNOWN').replace(/_/g, ' ')
}

export function formatReviewStatusTone(status) {
  if (status === 'confirmed') return 'accent'
  if (status === 'overridden') return 'info'
  if (status === 'needs_review') return 'warn'
  return 'neutral'
}

export function formatRawScore(score) {
  if (typeof score !== 'number' || !Number.isFinite(score)) return '—'
  return score.toFixed(1)
}

export function applyConfirmedClassification(items, updated) {
  if (!Array.isArray(items) || !updated?.id) return items || []
  return items.map((item) => (item.id === updated.id ? updated : item))
}

export function applyOverriddenClassification(items, payload) {
  const updated = payload?.classification
  const nextSections = Array.isArray(payload?.sections) ? payload.sections : null
  return {
    items: applyConfirmedClassification(items, updated),
    sections: nextSections,
  }
}

export function validateOverrideSelection(category) {
  if (!isValidPageCategory(category)) {
    return { valid: false, error: 'Select a valid document category.' }
  }
  return { valid: true, error: '' }
}
