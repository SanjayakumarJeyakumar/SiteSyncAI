import assert from 'node:assert/strict'
import test from 'node:test'

import {
  PAGE_DOCUMENT_CATEGORIES,
  UNCALIBRATED_SCORE_NOTE,
  applyConfirmedClassification,
  applyOverriddenClassification,
  formatPageCategoryLabel,
  formatRawScore,
  formatReviewStatusTone,
  isValidPageCategory,
  validateOverrideSelection,
} from './documentClassifications.js'

test('taxonomy and uncalibrated score disclaimer match backend contract', () => {
  assert.equal(PAGE_DOCUMENT_CATEGORIES.length, 10)
  assert.ok(isValidPageCategory('BOQ'))
  assert.ok(isValidPageCategory('PAYMENT_CERTIFICATE'))
  assert.ok(isValidPageCategory('NEEDS_REVIEW'))
  assert.equal(isValidPageCategory('INVALID_CAT'), false)
  assert.equal(
    UNCALIBRATED_SCORE_NOTE,
    'Raw score is an uncalibrated evidence score, not a probability.',
  )
})

test('formatRawScore renders plain numeric evidence score without percent sign', () => {
  assert.equal(formatRawScore(9), '9.0')
  assert.equal(formatRawScore(6.5), '6.5')
  assert.equal(formatRawScore(null), '—')
  assert.equal(formatRawScore(9.0).includes('%'), false)
})

test('confirm and override helpers preserve unrelated items and update sections', () => {
  const initial = [
    { id: 'c1', page_number: 1, predicted_category: 'BOQ', effective_category: 'BOQ', review_status: 'auto' },
    { id: 'c2', page_number: 2, predicted_category: 'UNKNOWN', effective_category: 'UNKNOWN', review_status: 'needs_review' },
    { id: 'c3', page_number: 3, predicted_category: 'BOQ', effective_category: 'BOQ', review_status: 'auto' },
  ]
  const confirmed = applyConfirmedClassification(initial, { ...initial[0], review_status: 'confirmed' })
  assert.equal(confirmed[0].review_status, 'confirmed')
  assert.equal(confirmed[1].review_status, 'needs_review')

  const overridden = applyOverriddenClassification(confirmed, {
    classification: {
      ...confirmed[1],
      human_override_category: 'STRUCTURAL',
      effective_category: 'STRUCTURAL',
      review_status: 'overridden',
    },
    sections: [
      { id: 's1', category: 'BOQ', start_page: 1, end_page: 1 },
      { id: 's2', category: 'STRUCTURAL', start_page: 2, end_page: 2 },
      { id: 's3', category: 'BOQ', start_page: 3, end_page: 3 },
    ],
  })
  assert.equal(overridden.items[1].predicted_category, 'UNKNOWN')
  assert.equal(overridden.items[1].effective_category, 'STRUCTURAL')
  assert.equal(overridden.sections.length, 3)
  assert.equal(overridden.sections[0].category, 'BOQ')
  assert.equal(overridden.sections[2].category, 'BOQ')
})

test('validateOverrideSelection and formatting helpers', () => {
  assert.equal(validateOverrideSelection('MEP').valid, true)
  assert.equal(validateOverrideSelection('BOGUS').valid, false)
  assert.equal(formatPageCategoryLabel('PAYMENT_CERTIFICATE'), 'PAYMENT CERTIFICATE')
  assert.equal(formatReviewStatusTone('confirmed'), 'accent')
  assert.equal(formatReviewStatusTone('overridden'), 'info')
  assert.equal(formatReviewStatusTone('needs_review'), 'warn')
})
