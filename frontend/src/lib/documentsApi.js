import { ApiError } from './api.js'

async function parseErrorDetail(response, fallback) {
  try {
    const payload = await response.json()
    if (typeof payload?.detail === 'string' && payload.detail.trim()) {
      return payload.detail
    }
    if (Array.isArray(payload?.detail) && payload.detail.length > 0) {
      return payload.detail
        .map((item) => {
          const msg = item?.msg || String(item)
          const loc = Array.isArray(item?.loc) ? item.loc.slice(1).join('.') : ''
          return loc ? `${loc}: ${msg}` : msg
        })
        .join(' · ')
    }
  } catch {
    // Non-JSON error body
  }
  return fallback
}

async function documentRequest(url, options = {}, fallbackError = 'Document request failed.') {
  const response = await fetch(url, {
    credentials: 'include',
    ...options,
  })
  if (response.status === 204) {
    return null
  }
  if (!response.ok) {
    const detail = await parseErrorDetail(response, fallbackError)
    throw new ApiError(detail, response.status)
  }
  return response.json()
}

export function listDocuments(
  projectId,
  { limit = 20, offset = 0, category, status, isArchived, signal } = {},
) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
  if (category) params.set('category', category)
  if (status) params.set('status', status)
  if (typeof isArchived === 'boolean') params.set('is_archived', String(isArchived))
  return documentRequest(
    `/api/v1/projects/${projectId}/documents?${params.toString()}`,
    { signal },
    'Could not load project documents.',
  )
}

export function uploadDocument(
  projectId,
  { file, title, category = 'other', description, idempotencyKey, signal } = {},
) {
  const formData = new FormData()
  formData.append('file', file)
  if (typeof title === 'string' && title.trim()) {
    formData.append('title', title.trim())
  }
  if (category) {
    formData.append('category', category)
  }
  if (typeof description === 'string' && description.trim()) {
    formData.append('description', description.trim())
  }
  if (typeof idempotencyKey === 'string' && idempotencyKey.trim()) {
    formData.append('idempotency_key', idempotencyKey.trim())
  }
  const headers = {}
  if (typeof idempotencyKey === 'string' && idempotencyKey.trim()) {
    headers['Idempotency-Key'] = idempotencyKey.trim()
  }
  // Never set Content-Type manually; browser appends multipart boundary.
  return documentRequest(
    `/api/v1/projects/${projectId}/documents`,
    { method: 'POST', body: formData, headers, signal },
    'Could not upload PDF document.',
  )
}

export function getDocumentDetails(documentId, { signal } = {}) {
  return documentRequest(
    `/api/v1/documents/${documentId}`,
    { signal },
    'Could not load document details.',
  )
}

export function listDocumentVersions(documentId, { signal } = {}) {
  return documentRequest(
    `/api/v1/documents/${documentId}/versions`,
    { signal },
    'Could not load document version history.',
  )
}

export function getDocumentJobStatus(documentId, jobId, { signal } = {}) {
  return documentRequest(
    `/api/v1/documents/${documentId}/jobs/${jobId}`,
    { signal },
    'Could not load document processing status.',
  )
}

export function getDocumentBoq(documentId, { versionId, signal } = {}) {
  const params = new URLSearchParams()
  if (versionId) params.set('version_id', versionId)
  const qs = params.toString()
  return documentRequest(
    `/api/v1/documents/${documentId}/boq${qs ? `?${qs}` : ''}`,
    { signal },
    'Could not load BOQ extraction results.',
  )
}

export async function getDocumentFile(
  documentId,
  { versionId, download = false, signal } = {},
) {
  const params = new URLSearchParams()
  if (versionId) params.set('version_id', versionId)
  if (download) params.set('download', 'true')
  const qs = params.toString()
  const response = await fetch(
    `/api/v1/documents/${documentId}/file${qs ? `?${qs}` : ''}`,
    { credentials: 'include', signal },
  )
  if (!response.ok) {
    const detail = await parseErrorDetail(response, 'Could not load PDF file.')
    throw new ApiError(detail, response.status)
  }
  const blob = await response.blob()
  const disposition = response.headers.get('Content-Disposition') || ''
  const match = /filename="([^"]+)"/i.exec(disposition)
  return {
    blob,
    filename: match ? match[1] : 'document.pdf',
    contentType: response.headers.get('Content-Type') || 'application/pdf',
  }
}

export function getDocumentPages(
  documentId,
  { versionId, pageNumber, limit = 10, offset = 0, includeBlocks = false, signal } = {},
) {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
    include_blocks: String(Boolean(includeBlocks)),
  })
  if (versionId) params.set('version_id', versionId)
  if (typeof pageNumber === 'number' && pageNumber >= 1) {
    params.set('page_number', String(pageNumber))
  }
  return documentRequest(
    `/api/v1/documents/${documentId}/pages?${params.toString()}`,
    { signal },
    'Could not load extracted page content.',
  )
}

export function startBoqReview(documentId, extractionId, { comment, signal } = {}) {
  const body = {}
  if (typeof comment === 'string' && comment.trim()) body.comment = comment.trim()
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/review/start`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    },
    'Could not start BOQ review.',
  )
}

export function correctBoqLineItem(
  documentId,
  extractionId,
  lineItemId,
  { fieldName, correctedValue, comment, signal } = {},
) {
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/items/${lineItemId}/corrections`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        field_name: fieldName,
        corrected_value: String(correctedValue),
        comment,
      }),
      signal,
    },
    'Could not save line-item correction.',
  )
}

export function approveBoqLineItem(
  documentId,
  extractionId,
  lineItemId,
  { approvedQuantity, approvedRate, approvedAmount, comment, signal } = {},
) {
  const body = {}
  if (approvedQuantity !== undefined && approvedQuantity !== null && approvedQuantity !== '') {
    body.approved_quantity = String(approvedQuantity)
  }
  if (approvedRate !== undefined && approvedRate !== null && approvedRate !== '') {
    body.approved_rate = String(approvedRate)
  }
  if (approvedAmount !== undefined && approvedAmount !== null && approvedAmount !== '') {
    body.approved_amount = String(approvedAmount)
  }
  if (typeof comment === 'string' && comment.trim()) body.comment = comment.trim()
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/items/${lineItemId}/approve`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    },
    'Could not approve line item.',
  )
}

export function correctBoqSummary(
  documentId,
  extractionId,
  { fieldName, correctedValue, comment, signal } = {},
) {
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/summary/corrections`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        field_name: fieldName,
        corrected_value: String(correctedValue),
        comment,
      }),
      signal,
    },
    'Could not save summary correction.',
  )
}

export function approveBoqSummary(
  documentId,
  extractionId,
  { approvedSubtotal, approvedGstRatePct, approvedGstAmount, approvedGrandTotal, signal } = {},
) {
  const body = {}
  if (approvedSubtotal !== undefined && approvedSubtotal !== null && approvedSubtotal !== '') {
    body.approved_subtotal = String(approvedSubtotal)
  }
  if (approvedGstRatePct !== undefined && approvedGstRatePct !== null && approvedGstRatePct !== '') {
    body.approved_gst_rate_pct = String(approvedGstRatePct)
  }
  if (approvedGstAmount !== undefined && approvedGstAmount !== null && approvedGstAmount !== '') {
    body.approved_gst_amount = String(approvedGstAmount)
  }
  if (approvedGrandTotal !== undefined && approvedGrandTotal !== null && approvedGrandTotal !== '') {
    body.approved_grand_total = String(approvedGrandTotal)
  }
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/summary/approve`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    },
    'Could not approve BOQ summary.',
  )
}

export function approveBoqExtraction(documentId, extractionId, { comment, signal } = {}) {
  const body = {}
  if (typeof comment === 'string' && comment.trim()) body.comment = comment.trim()
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/approve`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    },
    'Could not approve BOQ extraction.',
  )
}

export function rejectBoqExtraction(documentId, extractionId, { comment, signal } = {}) {
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/reject`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ comment }),
      signal,
    },
    'Could not reject BOQ extraction.',
  )
}

export function listBoqReviewEvents(
  documentId,
  extractionId,
  { limit = 50, offset = 0, signal } = {},
) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
  return documentRequest(
    `/api/v1/documents/${documentId}/boq/${extractionId}/review-events?${params.toString()}`,
    { signal },
    'Could not load review history.',
  )
}

export function getDocumentClassifications(documentId, { versionId, signal } = {}) {
  const params = new URLSearchParams()
  if (versionId) params.set('version_id', versionId)
  const qs = params.toString()
  return documentRequest(
    `/api/v1/documents/${documentId}/classifications${qs ? `?${qs}` : ''}`,
    { signal },
    'Could not load page classifications.',
  )
}

export function getDocumentSections(documentId, { versionId, signal } = {}) {
  const params = new URLSearchParams()
  if (versionId) params.set('version_id', versionId)
  const qs = params.toString()
  return documentRequest(
    `/api/v1/documents/${documentId}/sections${qs ? `?${qs}` : ''}`,
    { signal },
    'Could not load document sections.',
  )
}

export function confirmPageClassification(
  documentId,
  classificationId,
  { reason, signal } = {},
) {
  const body = {}
  if (typeof reason === 'string' && reason.trim()) body.reason = reason.trim()
  return documentRequest(
    `/api/v1/documents/${documentId}/classifications/${classificationId}/confirm`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    },
    'Could not confirm page classification.',
  )
}

export function overridePageClassification(
  documentId,
  classificationId,
  { newCategory, reason, signal } = {},
) {
  const body = { new_category: newCategory }
  if (typeof reason === 'string' && reason.trim()) body.reason = reason.trim()
  return documentRequest(
    `/api/v1/documents/${documentId}/classifications/${classificationId}/override`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    },
    'Could not override page classification.',
  )
}
