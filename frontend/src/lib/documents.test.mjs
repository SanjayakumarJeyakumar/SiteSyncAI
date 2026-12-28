import assert from 'node:assert/strict'
import test from 'node:test'

import {
  classifyDocumentOutcome,
  createDocumentJobPoller,
  deriveBoqReviewPermissions,
  formatDocumentApiError,
  formatExactDecimal,
  validateDecimalInput,
  validatePdfFile,
} from './documents.js'
import {
  approveBoqExtraction,
  approveBoqLineItem,
  approveBoqSummary,
  correctBoqLineItem,
  correctBoqSummary,
  getDocumentBoq,
  listBoqReviewEvents,
  listDocuments,
  rejectBoqExtraction,
  startBoqReview,
  uploadDocument,
} from './documentsApi.js'

test('validatePdfFile enforces extension, MIME, traversal safety, non-empty, and size limit', () => {
  assert.equal(validatePdfFile({ name: 'boq.pdf', type: 'application/pdf', size: 1024 }).valid, true)
  assert.equal(validatePdfFile({ name: '../../evil.pdf', type: 'application/pdf', size: 1024 }).valid, false)
  assert.equal(validatePdfFile({ name: 'sub/boq.pdf', type: 'application/pdf', size: 1024 }).valid, false)
  assert.equal(validatePdfFile({ name: 'notes.txt', type: 'text/plain', size: 1024 }).valid, false)
  assert.equal(validatePdfFile({ name: 'fake.pdf', type: 'text/plain', size: 1024 }).valid, false)
  assert.equal(validatePdfFile({ name: 'empty.pdf', type: 'application/pdf', size: 0 }).valid, false)
  assert.equal(validatePdfFile({ name: 'huge.pdf', type: 'application/pdf', size: 60 * 1024 * 1024 }).valid, false)
})

test('validateDecimalInput preserves exact decimal strings and rejects invalid values without Number()', () => {
  const ok = validateDecimalInput('123456789012.123456', { maxIntDigits: 12, maxScale: 6, label: 'Quantity' })
  assert.deepEqual(ok, { valid: true, value: '123456789012.123456', error: '' })
  assert.equal(formatExactDecimal('0.100000'), '0.100000')
  assert.equal(formatExactDecimal(null), '—')

  // Precision beyond IEEE-754 float safety stays exact
  const precise = validateDecimalInput('9999999999999999.99', { maxIntDigits: 16, maxScale: 2, label: 'Amount' })
  assert.equal(precise.valid, true)
  assert.equal(precise.value, '9999999999999999.99')

  for (const bad of ['NaN', 'Infinity', '-Infinity', '-1.00', '1.1234567', '1e5', 'abc', '']) {
    const res = validateDecimalInput(bad, { maxIntDigits: 12, maxScale: 6, label: 'Quantity' })
    assert.equal(res.valid, false, `Expected invalid for ${bad}`)
  }

  assert.equal(validateDecimalInput('100.001', { maxIntDigits: 3, maxScale: 3, max: '100', label: 'GST' }).valid, false)
  assert.equal(validateDecimalInput('100.000', { maxIntDigits: 3, maxScale: 3, max: '100', label: 'GST' }).valid, true)
  assert.equal(validateDecimalInput(12.34, { label: 'Rate' }).valid, false)
})

test('classifyDocumentOutcome distinguishes all backend job and outcome states', () => {
  assert.equal(classifyDocumentOutcome({ jobStatus: 'queued' }).label, 'Queued')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'queued', errorCode: 'SUBPROCESS_TIMEOUT', attempts: 1, maxAttempts: 3 }).tone, 'warn')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'processing', attempts: 1, maxAttempts: 3 }).terminal, false)
  assert.equal(classifyDocumentOutcome({ jobStatus: 'succeeded', processingStatus: 'ready', outcomeCode: 'BOQ_EXTRACTED' }).label, 'BOQ extracted')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'succeeded', processingStatus: 'partial', outcomeCode: 'BOQ_NOT_DETECTED' }).label, 'BOQ not detected')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'succeeded', processingStatus: 'failed', outcomeCode: 'OCR_NO_READABLE_TEXT' }).label, 'No readable OCR text')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'succeeded', processingStatus: 'failed', outcomeCode: 'NO_EXTRACTABLE_TEXT' }).label, 'No extractable text')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'succeeded', processingStatus: 'partial', outcomeCode: 'PARTIAL_EXTRACTION' }).label, 'Partial extraction')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'failed', processingStatus: 'failed', outcomeCode: 'UNSUPPORTED_MIXED_DOCUMENT' }).label, 'Unsupported mixed PDF')
  assert.equal(classifyDocumentOutcome({ jobStatus: 'failed', processingStatus: 'failed', errorCode: 'CORRUPT_PDF' }).tone, 'danger')
})

test('deriveBoqReviewPermissions gates actions by backend status and readOnly state', () => {
  const extracted = deriveBoqReviewPermissions({ extraction: { review_status: 'extracted' }, items: [], summary: null })
  assert.equal(extracted.canStartReview, true)
  assert.equal(extracted.canApproveExtraction, false)

  const partial = deriveBoqReviewPermissions({
    extraction: { review_status: 'under_review' },
    items: [{ review_status: 'approved' }, { review_status: 'under_review' }],
    summary: { review_status: 'under_review' },
  })
  assert.equal(partial.canApproveExtraction, false)
  assert.equal(partial.canRejectExtraction, true)
  assert.equal(partial.canApproveSummary, true)

  const ready = deriveBoqReviewPermissions({
    extraction: { review_status: 'under_review' },
    items: [{ review_status: 'approved' }],
    summary: { review_status: 'approved' },
  })
  assert.equal(ready.canApproveExtraction, true)

  const readonly = deriveBoqReviewPermissions({
    extraction: { review_status: 'under_review' },
    items: [{ review_status: 'approved' }],
    summary: { review_status: 'approved' },
    readOnly: true,
  })
  assert.equal(readonly.canApproveExtraction, false)
  assert.equal(readonly.canCorrectItem, false)

  const rejected = deriveBoqReviewPermissions({
    extraction: { review_status: 'rejected' },
    items: [{ review_status: 'approved' }],
    summary: null,
  })
  assert.equal(rejected.isFinal, true)
  assert.equal(rejected.canApproveExtraction, false)
})

test('createDocumentJobPoller stops on terminal status and on 403', async () => {
  const states = ['queued', 'processing', 'succeeded']
  let idx = 0
  let completed = false
  const updates = []

  await new Promise((resolve) => {
    createDocumentJobPoller({
      documentId: 'doc-1',
      jobId: 'job-1',
      intervalMs: 5,
      fetchJob: async () => ({ id: 'job-1', status: states[idx++] }),
      onUpdate: (job) => updates.push(job.status),
      onComplete: () => {
        completed = true
        resolve()
      },
    })
  })
  assert.equal(completed, true)
  assert.deepEqual(updates, ['queued', 'processing', 'succeeded'])
  assert.equal(idx, 3)

  let errCalls = 0
  await new Promise((resolve) => {
    createDocumentJobPoller({
      documentId: 'doc-1',
      jobId: 'job-2',
      intervalMs: 5,
      fetchJob: async () => {
        errCalls += 1
        const err = new Error('Forbidden')
        err.status = 403
        throw err
      },
      onError: () => resolve(),
    })
  })
  await new Promise((r) => setTimeout(r, 25))
  assert.equal(errCalls, 1)
})

test('documentsApi sends credentials, FormData without manual Content-Type, exact decimal strings, and surfaces 403/404/409', async () => {
  const calls = []
  const origFetch = globalThis.fetch
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, options })
    return {
      ok: true,
      status: 200,
      json: async () => ({ ok: true }),
    }
  }
  try {
    await listDocuments('p1', { limit: 15, offset: 30, category: 'boq', status: 'ready', isArchived: false })
    assert.equal(calls[0].url, '/api/v1/projects/p1/documents?limit=15&offset=30&category=boq&status=ready&is_archived=false')
    assert.equal(calls[0].options.credentials, 'include')

    const fakeFile = new Blob(['%PDF-1.4'], { type: 'application/pdf' })
    await uploadDocument('p1', { file: fakeFile, title: 'T', category: 'boq', idempotencyKey: 'k-1' })
    assert.equal(calls[1].options.method, 'POST')
    assert.equal(calls[1].options.headers['Idempotency-Key'], 'k-1')
    assert.equal(calls[1].options.headers['Content-Type'], undefined)
    assert.ok(calls[1].options.body instanceof FormData)

    await startBoqReview('d1', 'e1', { comment: 'start' })
    await correctBoqLineItem('d1', 'e1', 'i1', { fieldName: 'quantity', correctedValue: '12.654321', comment: 'recheck' })
    const corrBody = JSON.parse(calls[3].options.body)
    assert.equal(typeof corrBody.corrected_value, 'string')
    assert.equal(corrBody.corrected_value, '12.654321')
    await approveBoqLineItem('d1', 'e1', 'i1', { approvedAmount: '670632.51' })
    await correctBoqSummary('d1', 'e1', { fieldName: 'grand_total', correctedValue: '125000.00', comment: 'adj' })
    await approveBoqSummary('d1', 'e1', {})
    await approveBoqExtraction('d1', 'e1', { comment: 'ok' })
    await rejectBoqExtraction('d1', 'e1', { comment: 'wrong rev' })
    await listBoqReviewEvents('d1', 'e1', { limit: 20, offset: 0 })
    await getDocumentBoq('d1', { versionId: 'v2' })
    assert.equal(calls[10].url, '/api/v1/documents/d1/boq?version_id=v2')

    // Verify 403/404/409 ApiError status propagation
    for (const statusCode of [403, 404, 409]) {
      globalThis.fetch = async () => ({
        ok: false,
        status: statusCode,
        json: async () => ({ detail: `Err ${statusCode}` }),
      })
      await assert.rejects(
        () => approveBoqExtraction('d1', 'e1', {}),
        (err) => err.status === statusCode && formatDocumentApiError(err).includes(String(statusCode)),
      )
    }
  } finally {
    globalThis.fetch = origFetch
  }
})
