import assert from 'node:assert/strict'
import test from 'node:test'

import {
  dedupeLeadingHeaderRow,
  describeEmptyPageState,
  formatExtractionConfidenceDisplay,
  normalizeTablesPayload,
} from './documentViewer.js'

test('normalizeTablesPayload handles arrays, {tables}, legacy {items}, and empty values', () => {
  assert.deepEqual(normalizeTablesPayload(null), [])
  assert.deepEqual(normalizeTablesPayload([]), [])
  assert.equal(normalizeTablesPayload([{ headers: ['A'], rows: [['1']] }]).length, 1)
  assert.equal(
    normalizeTablesPayload({ tables: [{ headers: ['A'], rows: [['1']] }, { headers: ['B'], rows: [['2']] }] }).length,
    2,
  )
  const legacy = normalizeTablesPayload({ items: [{ item: '1', description: 'PCC', provenance: {} }] })
  assert.equal(legacy.length, 1)
  assert.deepEqual(legacy[0].headers, ['item', 'description'])
  assert.deepEqual(legacy[0].rows, [['1', 'PCC']])
})

test('dedupeLeadingHeaderRow strips exact Docling duplicate header row only', () => {
  const headers = ['Section', 'Description', 'Page']
  const dupRows = [
    ['Section', 'Description', 'Page'],
    ['Section 1', 'Dates', '3'],
  ]
  assert.deepEqual(dedupeLeadingHeaderRow(headers, dupRows), [['Section 1', 'Dates', '3']])

  const caseTrimRows = [
    ['  section ', 'DESCRIPTION', 'page'],
    ['Section 1', 'Dates', '3'],
  ]
  assert.deepEqual(dedupeLeadingHeaderRow(headers, caseTrimRows), [['Section 1', 'Dates', '3']])

  const nonDupRows = [
    ['Section 1', 'Dates', '3'],
    ['Section 2', 'ITB', '8'],
  ]
  assert.deepEqual(dedupeLeadingHeaderRow(headers, nonDupRows), nonDupRows)

  assert.deepEqual(dedupeLeadingHeaderRow([], nonDupRows), nonDupRows)
  assert.deepEqual(dedupeLeadingHeaderRow(headers, [['only-one']]), [['only-one']])
})

test('formatExtractionConfidenceDisplay distinguishes digital text from OCR confidence', () => {
  assert.equal(
    formatExtractionConfidenceDisplay('digital_text', null),
    'Not applicable — digital text extraction',
  )
  assert.equal(
    formatExtractionConfidenceDisplay('digital_text', undefined),
    'Not applicable — digital text extraction',
  )
  assert.equal(formatExtractionConfidenceDisplay('ocr', 0.977569), '97.8%')
  assert.equal(formatExtractionConfidenceDisplay('ocr', 0), '0.0%')
  assert.equal(formatExtractionConfidenceDisplay('ocr', null), 'Unavailable')
})

test('describeEmptyPageState distinguishes pending, processing, failed, and empty outcomes', () => {
  const queued = describeEmptyPageState({ processingStatus: 'pending', jobStatus: 'queued' })
  assert.equal(queued.title, 'Waiting for document processing.')
  assert.match(queued.description, /queued/i)

  const processing = describeEmptyPageState({
    processingStatus: 'pending',
    jobStatus: 'processing',
    attempts: 1,
    maxAttempts: 3,
  })
  assert.equal(processing.title, 'Waiting for document processing.')
  assert.match(processing.description, /attempt 1\/3/i)

  const pendingNoJob = describeEmptyPageState({ processingStatus: 'pending' })
  assert.equal(pendingNoJob.title, 'Waiting for document processing.')

  const failed = describeEmptyPageState({
    processingStatus: 'failed',
    jobStatus: 'failed',
    errorCode: 'OCR_TIMEOUT',
    attempts: 3,
    maxAttempts: 3,
  })
  assert.equal(failed.title, 'Document processing failed')
  assert.match(failed.description, /OCR_TIMEOUT/)
  assert.match(failed.description, /3\/3/)

  const noText = describeEmptyPageState({
    processingStatus: 'failed',
    jobStatus: 'succeeded',
    outcomeCode: 'NO_EXTRACTABLE_TEXT',
  })
  assert.equal(noText.title, 'No extractable text found')
  assert.match(noText.description, /NO_EXTRACTABLE_TEXT/)
})
