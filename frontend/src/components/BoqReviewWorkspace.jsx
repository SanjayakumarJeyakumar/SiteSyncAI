import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  LINE_ITEM_CORRECTION_FIELDS,
  SUMMARY_CORRECTION_FIELDS,
  deriveBoqReviewPermissions,
  formatDocumentApiError,
  formatExactDecimal,
  formatReviewEventType,
  reconciliationMeta,
  reviewStatusMeta,
} from '../lib/documents.js'
import {
  approveBoqExtraction,
  approveBoqLineItem,
  approveBoqSummary,
  correctBoqLineItem,
  correctBoqSummary,
  getDocumentBoq,
  listBoqReviewEvents,
  rejectBoqExtraction,
  startBoqReview,
} from '../lib/documentsApi.js'
import { BoqCorrectionModal } from './BoqCorrectionModal.jsx'
import { Button, EmptyState, ErrorState, LoadingState, Modal, StatusIndicator } from './ui.jsx'

function ValueStack({ orig, norm, corr, appr }) {
  return (
    <div className="boq-val-stack">
      <div className="boq-val-row" title="Original extracted text (immutable)">
        <span className="boq-val-tag boq-tag-orig">Orig</span>
        <span>{formatExactDecimal(orig)}</span>
      </div>
      {norm !== undefined && (
        <div className="boq-val-row" title="Normalized decimal value (immutable)">
          <span className="boq-val-tag boq-tag-norm">Norm</span>
          <span>{formatExactDecimal(norm)}</span>
        </div>
      )}
      {corr !== null && corr !== undefined && corr !== '' && (
        <div className="boq-val-row" title="Human-corrected value">
          <span className="boq-val-tag boq-tag-corr">Corr</span>
          <span>{formatExactDecimal(corr)}</span>
        </div>
      )}
      {appr !== null && appr !== undefined && appr !== '' && (
        <div className="boq-val-row" title="Approved value eligible for downstream use">
          <span className="boq-val-tag boq-tag-appr">Appr</span>
          <span>{formatExactDecimal(appr)}</span>
        </div>
      )}
    </div>
  )
}

function RejectExtractionModal({ onClose, onConfirm }) {
  const [comment, setComment] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function handleSubmit(event) {
    event.preventDefault()
    const trimmed = comment.trim()
    if (!trimmed) {
      setError('A non-blank rejection reason is required.')
      return
    }
    setBusy(true)
    setError('')
    try {
      await onConfirm(trimmed)
      onClose()
    } catch (err) {
      setError(formatDocumentApiError(err, 'Could not reject extraction.'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal
      title="Reject BOQ Extraction"
      subtitle="Rejection is permanent for this extraction generation and recorded in the audit log."
      onClose={onClose}
      maxWidth={480}
    >
      <form className="form-stack" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="boq-reject-reason">Rejection reason (required)</label>
          <textarea
            id="boq-reject-reason"
            rows={3}
            maxLength={2000}
            value={comment}
            onChange={(e) => setComment(e.target.value)}
            placeholder="Explain why this extraction is rejected…"
            disabled={busy}
          />
        </div>
        {error && <ErrorState message={error} />}
        <div className="modal-actions">
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="submit" variant="danger" disabled={busy}>
            {busy ? 'Rejecting…' : 'Reject extraction'}
          </Button>
        </div>
      </form>
    </Modal>
  )
}

const HISTORY_PAGE_SIZE = 20

export function BoqReviewWorkspace({ documentId, versionId, onNotice }) {
  const [boq, setBoq] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const [permissionDenied, setPermissionDenied] = useState(false)
  const [busyKey, setBusyKey] = useState('')

  const [editingItem, setEditingItem] = useState(null)
  const [editingSummary, setEditingSummary] = useState(false)
  const [rejectOpen, setRejectOpen] = useState(false)

  const [events, setEvents] = useState([])
  const [eventsTotal, setEventsTotal] = useState(0)
  const [eventsOffset, setEventsOffset] = useState(0)
  const [eventsLoading, setEventsLoading] = useState(false)
  const [eventsError, setEventsError] = useState('')

  const loadBoq = useCallback(
    async (signal) => {
      if (!documentId) return
      setLoading(true)
      setError('')
      try {
        const data = await getDocumentBoq(documentId, { versionId, signal })
        if (signal?.aborted) return
        setBoq(data)
      } catch (err) {
        if (signal?.aborted || err?.name === 'AbortError') return
        setBoq(null)
        setError(
          err?.status === 404
            ? 'No BOQ extraction exists yet for this document version.'
            : formatDocumentApiError(err, 'Could not load BOQ extraction.'),
        )
      } finally {
        if (!signal?.aborted) setLoading(false)
      }
    },
    [documentId, versionId],
  )

  const extractionId = boq?.extraction?.id || ''

  const loadEvents = useCallback(
    async (offset = 0, signal) => {
      if (!documentId || !extractionId) return
      setEventsLoading(true)
      setEventsError('')
      try {
        const data = await listBoqReviewEvents(documentId, extractionId, {
          limit: HISTORY_PAGE_SIZE,
          offset,
          signal,
        })
        if (signal?.aborted) return
        setEvents(data.items || [])
        setEventsTotal(data.total || 0)
        setEventsOffset(offset)
      } catch (err) {
        if (signal?.aborted || err?.name === 'AbortError') return
        setEventsError(formatDocumentApiError(err, 'Could not load review history.'))
      } finally {
        if (!signal?.aborted) setEventsLoading(false)
      }
    },
    [documentId, extractionId],
  )

  useEffect(() => {
    const controller = new AbortController()
    let active = true
    queueMicrotask(() => {
      if (!active) return
      loadBoq(controller.signal)
    })
    return () => {
      active = false
      controller.abort()
    }
  }, [loadBoq])

  useEffect(() => {
    if (!extractionId) return undefined
    const controller = new AbortController()
    let active = true
    queueMicrotask(() => {
      if (!active) return
      loadEvents(0, controller.signal)
    })
    return () => {
      active = false
      controller.abort()
    }
  }, [extractionId, loadEvents])

  const perms = useMemo(
    () =>
      deriveBoqReviewPermissions({
        extraction: boq?.extraction,
        items: boq?.items || [],
        summary: boq?.summary || null,
        readOnly: permissionDenied,
      }),
    [boq, permissionDenied],
  )

  function handleActionFailure(err, fallback) {
    if (err?.status === 403) {
      setPermissionDenied(true)
    }
    setActionError(formatDocumentApiError(err, fallback))
  }

  async function refreshAfterMutation(noticeMessage) {
    await loadBoq()
    if (extractionId) {
      await loadEvents(0)
    }
    if (noticeMessage) onNotice?.({ tone: 'success', message: noticeMessage })
  }

  async function handleStartReview() {
    if (!boq || busyKey) return
    setActionError('')
    setBusyKey('start')
    try {
      await startBoqReview(documentId, boq.extraction.id)
      await refreshAfterMutation('BOQ review started.')
    } catch (err) {
      handleActionFailure(err, 'Could not start review.')
    } finally {
      setBusyKey('')
    }
  }

  async function handleApproveItem(itemId) {
    if (!boq || busyKey) return
    setActionError('')
    setBusyKey(`item:${itemId}`)
    try {
      await approveBoqLineItem(documentId, boq.extraction.id, itemId)
      await refreshAfterMutation('Line item approved.')
    } catch (err) {
      handleActionFailure(err, 'Could not approve line item.')
    } finally {
      setBusyKey('')
    }
  }

  async function handleApproveSummary() {
    if (!boq || busyKey) return
    setActionError('')
    setBusyKey('summary')
    try {
      await approveBoqSummary(documentId, boq.extraction.id)
      await refreshAfterMutation('BOQ summary approved.')
    } catch (err) {
      handleActionFailure(err, 'Could not approve BOQ summary.')
    } finally {
      setBusyKey('')
    }
  }

  async function handleApproveExtraction() {
    if (!boq || busyKey) return
    setActionError('')
    setBusyKey('ext-approve')
    try {
      await approveBoqExtraction(documentId, boq.extraction.id)
      await refreshAfterMutation('BOQ extraction approved for downstream use.')
    } catch (err) {
      handleActionFailure(err, 'Could not approve extraction.')
    } finally {
      setBusyKey('')
    }
  }

  if (loading) return <LoadingState label="Loading BOQ extraction…" />
  if (error) return <EmptyState title="BOQ results unavailable" description={error} />
  if (!boq) return null

  const { extraction, items = [], summary } = boq
  const extMeta = reviewStatusMeta(extraction.review_status)
  const bannerTone =
    extraction.review_status === 'approved'
      ? 'boq-banner-accent'
      : extraction.review_status === 'under_review'
        ? 'boq-banner-info'
        : extraction.review_status === 'rejected'
          ? 'boq-banner-warn'
          : ''

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      {permissionDenied && (
        <div className="alert alert-error" role="alert">
          The server rejected modification (403 Forbidden). You have read-only access to this project&apos;s BOQ.
        </div>
      )}

      {actionError && <ErrorState message={actionError} />}

      <div className={`boq-banner ${bannerTone}`}>
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4, flexWrap: 'wrap' }}>
            <strong style={{ fontSize: 14 }}>BOQ Extraction Review</strong>
            <StatusIndicator tone={extMeta.tone} dot>{extMeta.label}</StatusIndicator>
            <StatusIndicator tone={extraction.is_eligible_for_downstream ? 'accent' : 'neutral'}>
              {extraction.is_eligible_for_downstream ? 'Eligible for progress' : 'Not yet approved'}
            </StatusIndicator>
            <span className="boq-mono" style={{ color: 'var(--muted)' }}>
              {extraction.outcome_code} · gen {extraction.extraction_generation} · {extraction.extraction_engine}
            </span>
          </div>
          <small style={{ color: 'var(--muted)' }}>
            {extraction.review_status === 'extracted' && 'Start review to unlock corrections and line-item approvals.'}
            {extraction.review_status === 'under_review' && 'All line items and summary (when present) must be approved before extraction approval.'}
            {extraction.review_status === 'approved' && 'This extraction is finalized and eligible for downstream construction progress calculations.'}
            {extraction.review_status === 'rejected' && `This extraction was rejected${extraction.review_comment ? `: ${extraction.review_comment}` : '.'}`}
          </small>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
          {perms.canStartReview && (
            <Button variant="primary" size="sm" disabled={Boolean(busyKey)} onClick={handleStartReview}>
              {busyKey === 'start' ? 'Starting…' : 'Start review'}
            </Button>
          )}
          {extraction.review_status === 'under_review' && (
            <>
              <Button
                variant="danger"
                size="sm"
                disabled={!perms.canRejectExtraction || Boolean(busyKey)}
                onClick={() => setRejectOpen(true)}
              >
                Reject extraction
              </Button>
              <Button
                variant="primary"
                size="sm"
                disabled={!perms.canApproveExtraction || Boolean(busyKey)}
                title={!perms.allItemsApproved ? 'Approve all line items first' : !perms.summaryApproved ? 'Approve summary first' : 'Approve complete extraction'}
                onClick={handleApproveExtraction}
              >
                {busyKey === 'ext-approve' ? 'Approving…' : 'Approve extraction'}
              </Button>
            </>
          )}
        </div>
      </div>

      {/* Line Items Table */}
      <section>
        <div className="surface-head" style={{ marginBottom: 8 }}>
          <div>
            <h3>Line items ({items.length})</h3>
            <p>Original extracted and normalized values are immutable. Corrections and approvals are stored separately.</p>
          </div>
        </div>

        {items.length === 0 ? (
          <EmptyState
            compact
            title="No BOQ line items"
            description={`Outcome code: ${extraction.outcome_code}.`}
          />
        ) : (
          <div className="docs-table-wrap">
            <table className="docs-table">
              <thead>
                <tr>
                  <th>#</th>
                  <th>Item</th>
                  <th>Description</th>
                  <th>Grade</th>
                  <th>Unit</th>
                  <th>Quantity</th>
                  <th>Rate</th>
                  <th>Amount</th>
                  <th>Status</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const st = reviewStatusMeta(item.review_status)
                  const canEditRow = perms.canCorrectItem && item.review_status === 'under_review'
                  const canApproveRow = perms.canApproveItem && item.review_status === 'under_review'
                  return (
                    <tr key={item.id}>
                      <td className="boq-mono">{item.row_index + 1}</td>
                      <td className="boq-mono">
                        {item.item_code || '—'}
                        {item.page_number ? (
                          <div style={{ fontSize: 10, color: 'var(--muted)' }}>p.{item.page_number}</div>
                        ) : null}
                      </td>
                      <td>
                        <ValueStack
                          orig={item.original.description}
                          corr={item.corrected.description}
                        />
                      </td>
                      <td>
                        <ValueStack
                          orig={item.original.grade}
                          corr={item.corrected.grade}
                        />
                      </td>
                      <td>
                        <ValueStack
                          orig={item.original.unit}
                          corr={item.corrected.unit}
                        />
                      </td>
                      <td>
                        <ValueStack
                          orig={item.original.quantity_text}
                          norm={item.original.normalized_quantity}
                          corr={item.corrected.quantity}
                          appr={item.approved.quantity}
                        />
                      </td>
                      <td>
                        <ValueStack
                          orig={item.original.rate_text}
                          norm={item.original.normalized_rate}
                          corr={item.corrected.rate}
                          appr={item.approved.rate}
                        />
                      </td>
                      <td>
                        <ValueStack
                          orig={item.original.amount_text}
                          norm={item.original.normalized_amount}
                          corr={item.corrected.amount}
                          appr={item.approved.amount}
                        />
                        {item.original.amount_valid === false && (
                          <div style={{ marginTop: 4 }}>
                            <StatusIndicator tone="danger">Math mismatch</StatusIndicator>
                          </div>
                        )}
                      </td>
                      <td>
                        <StatusIndicator tone={st.tone}>{st.label}</StatusIndicator>
                      </td>
                      <td>
                        <div className="boq-actions-col">
                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={!canEditRow || Boolean(busyKey)}
                            onClick={() => setEditingItem(item)}
                          >
                            Correct
                          </Button>
                          <Button
                            variant="primary"
                            size="sm"
                            disabled={!canApproveRow || Boolean(busyKey)}
                            onClick={() => handleApproveItem(item.id)}
                          >
                            {busyKey === `item:${item.id}` ? 'Saving…' : 'Approve'}
                          </Button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Summary Review */}
      {summary && (
        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <h3>BOQ Commercial Summary</h3>
                <StatusIndicator tone={reviewStatusMeta(summary.review_status).tone}>
                  {reviewStatusMeta(summary.review_status).label}
                </StatusIndicator>
                <StatusIndicator tone={reconciliationMeta(summary.reconciliation_status).tone}>
                  Reconciliation: {reconciliationMeta(summary.reconciliation_status).label}
                </StatusIndicator>
              </div>
              <p>Exact decimal values preserved as strings (zero floating-point rounding).</p>
            </div>
            <div style={{ display: 'flex', gap: 8 }}>
              <Button
                variant="secondary"
                size="sm"
                disabled={!perms.canCorrectSummary || Boolean(busyKey)}
                onClick={() => setEditingSummary(true)}
              >
                Correct summary
              </Button>
              <Button
                variant="primary"
                size="sm"
                disabled={!perms.canApproveSummary || Boolean(busyKey)}
                onClick={handleApproveSummary}
              >
                {busyKey === 'summary' ? 'Approving…' : 'Approve summary'}
              </Button>
            </div>
          </div>

          <div className="boq-summary-grid">
            <div className="boq-summary-card">
              <div className="docs-meta-label">Subtotal</div>
              <ValueStack
                orig={summary.original_subtotal_text}
                norm={summary.normalized_subtotal}
                corr={summary.corrected_subtotal}
                appr={summary.approved_subtotal}
              />
            </div>
            <div className="boq-summary-card">
              <div className="docs-meta-label">GST Rate (%)</div>
              <ValueStack
                orig={summary.original_gst_rate_text}
                norm={summary.normalized_gst_rate_pct}
                corr={summary.corrected_gst_rate_pct}
                appr={summary.approved_gst_rate_pct}
              />
            </div>
            <div className="boq-summary-card">
              <div className="docs-meta-label">GST Amount</div>
              <ValueStack
                orig={summary.original_gst_amount_text}
                norm={summary.normalized_gst_amount}
                corr={summary.corrected_gst_amount}
                appr={summary.approved_gst_amount}
              />
            </div>
            <div className="boq-summary-card">
              <div className="docs-meta-label">Grand Total</div>
              <ValueStack
                orig={summary.original_grand_total_text}
                norm={summary.normalized_grand_total}
                corr={summary.corrected_grand_total}
                appr={summary.approved_grand_total}
              />
            </div>
          </div>
        </section>
      )}

      {/* Append-only Review History */}
      <section className="surface surface-pad">
        <div className="surface-head">
          <div>
            <h3>Review History ({eventsTotal})</h3>
            <p>Append-only audit trail recorded by PostgreSQL.</p>
          </div>
        </div>

        {eventsLoading ? (
          <LoadingState label="Loading review history…" />
        ) : eventsError ? (
          <ErrorState message={eventsError} onRetry={() => loadEvents(eventsOffset)} />
        ) : events.length === 0 ? (
          <EmptyState compact title="No review events yet" description="Events appear when review starts, fields are corrected, or items/extractions are approved or rejected." />
        ) : (
          <>
            <div className="boq-history-list">
              {events.map((ev) => (
                <article key={ev.id} className="boq-history-item">
                  <div className="boq-history-top">
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <strong>{formatReviewEventType(ev.event_type)}</strong>
                      {ev.field_name && <StatusIndicator tone="info">{ev.field_name}</StatusIndicator>}
                    </div>
                    <small style={{ color: 'var(--muted)' }}>
                      {new Date(ev.created_at).toLocaleString()}
                    </small>
                  </div>
                  <div style={{ fontSize: 12, color: 'var(--ink-secondary)' }}>
                    Reviewer: <span className="boq-mono" title={ev.reviewer_id}>{String(ev.reviewer_id).slice(0, 8)}…</span>
                    {ev.line_item_id ? (
                      <>
                        {' · '}Line item: <span className="boq-mono" title={ev.line_item_id}>{String(ev.line_item_id).slice(0, 8)}…</span>
                      </>
                    ) : null}
                  </div>
                  {(ev.original_value !== null || ev.corrected_value !== null) && (
                    <div className="boq-mono" style={{ marginTop: 4, fontSize: 11.5 }}>
                      {formatExactDecimal(ev.original_value)} → <strong>{formatExactDecimal(ev.corrected_value)}</strong>
                    </div>
                  )}
                  {ev.review_comment && (
                    <div style={{ marginTop: 4, fontSize: 12, color: 'var(--ink-secondary)' }}>
                      “{ev.review_comment}”
                    </div>
                  )}
                </article>
              ))}
            </div>
            {eventsTotal > HISTORY_PAGE_SIZE && (
              <div className="docs-pagination">
                <span>
                  Showing {eventsOffset + 1}–{Math.min(eventsOffset + events.length, eventsTotal)} of {eventsTotal}
                </span>
                <div style={{ display: 'flex', gap: 8 }}>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={eventsOffset === 0 || eventsLoading}
                    onClick={() => loadEvents(Math.max(0, eventsOffset - HISTORY_PAGE_SIZE))}
                  >
                    Previous
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={eventsOffset + events.length >= eventsTotal || eventsLoading}
                    onClick={() => loadEvents(eventsOffset + HISTORY_PAGE_SIZE)}
                  >
                    Next
                  </Button>
                </div>
              </div>
            )}
          </>
        )}
      </section>

      {editingItem && (
        <BoqCorrectionModal
          title={`Correct Line Item #${editingItem.row_index + 1}${editingItem.item_code ? ` (${editingItem.item_code})` : ''}`}
          subtitle="Original extracted evidence remains immutable. Changes are recorded in boq_review_events."
          fields={LINE_ITEM_CORRECTION_FIELDS}
          initialFieldName="quantity"
          getOriginalValue={(f) => {
            if (f === 'quantity') return editingItem.original.quantity_text
            if (f === 'rate') return editingItem.original.rate_text
            if (f === 'amount') return editingItem.original.amount_text
            return editingItem.original[f]
          }}
          getNormalizedValue={(f) => {
            if (f === 'quantity') return editingItem.original.normalized_quantity
            if (f === 'rate') return editingItem.original.normalized_rate
            if (f === 'amount') return editingItem.original.normalized_amount
            return editingItem.original[f]
          }}
          getCurrentCorrectedValue={(f) => editingItem.corrected[f]}
          onClose={() => setEditingItem(null)}
          onSubmit={async ({ fieldName, correctedValue, comment }) => {
            await correctBoqLineItem(documentId, extraction.id, editingItem.id, {
              fieldName,
              correctedValue,
              comment,
            })
            await refreshAfterMutation(`Corrected ${fieldName} on item #${editingItem.row_index + 1}.`)
          }}
        />
      )}

      {editingSummary && summary && (
        <BoqCorrectionModal
          title="Correct BOQ Commercial Summary"
          subtitle="Original extracted summary values remain immutable."
          fields={SUMMARY_CORRECTION_FIELDS}
          initialFieldName="grand_total"
          getOriginalValue={(f) => {
            if (f === 'subtotal') return summary.original_subtotal_text
            if (f === 'gst_rate_pct') return summary.original_gst_rate_text
            if (f === 'gst_amount') return summary.original_gst_amount_text
            return summary.original_grand_total_text
          }}
          getNormalizedValue={(f) => {
            if (f === 'subtotal') return summary.normalized_subtotal
            if (f === 'gst_rate_pct') return summary.normalized_gst_rate_pct
            if (f === 'gst_amount') return summary.normalized_gst_amount
            return summary.normalized_grand_total
          }}
          getCurrentCorrectedValue={(f) => summary[`corrected_${f}`]}
          onClose={() => setEditingSummary(false)}
          onSubmit={async ({ fieldName, correctedValue, comment }) => {
            await correctBoqSummary(documentId, extraction.id, {
              fieldName,
              correctedValue,
              comment,
            })
            await refreshAfterMutation(`Corrected summary ${fieldName}.`)
          }}
        />
      )}

      {rejectOpen && (
        <RejectExtractionModal
          onClose={() => setRejectOpen(false)}
          onConfirm={async (reason) => {
            await rejectBoqExtraction(documentId, extraction.id, { comment: reason })
            await refreshAfterMutation('BOQ extraction rejected.')
          }}
        />
      )}
    </div>
  )
}
