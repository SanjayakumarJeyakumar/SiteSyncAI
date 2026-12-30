import { useCallback, useEffect, useState } from 'react'
import {
  PAGE_DOCUMENT_CATEGORIES,
  UNCALIBRATED_SCORE_NOTE,
  applyConfirmedClassification,
  applyOverriddenClassification,
  formatPageCategoryLabel,
  formatRawScore,
  formatReviewStatusTone,
  validateOverrideSelection,
} from '../lib/documentClassifications.js'
import { formatDocumentApiError } from '../lib/documents.js'
import {
  confirmPageClassification,
  getDocumentClassifications,
  getDocumentSections,
  overridePageClassification,
} from '../lib/documentsApi.js'
import { Button, EmptyState, ErrorState, LoadingState, StatusIndicator } from './ui.jsx'

export function PageClassificationsPanel({
  documentId,
  versionId,
  canWrite = true,
  onNavigateToPage,
  onNotice,
}) {
  const [classifications, setClassifications] = useState([])
  const [sections, setSections] = useState([])
  const [generation, setGeneration] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const [busyId, setBusyId] = useState('')
  const [editingId, setEditingId] = useState('')
  const [overrideCategory, setOverrideCategory] = useState('BOQ')
  const [overrideReason, setOverrideReason] = useState('')
  const [readOnlyLocked, setReadOnlyLocked] = useState(false)

  const loadData = useCallback(
    async (signal) => {
      if (!documentId) return
      setLoading(true)
      setError('')
      setActionError('')
      try {
        const [clsRes, secRes] = await Promise.all([
          getDocumentClassifications(documentId, { versionId: versionId || undefined, signal }),
          getDocumentSections(documentId, { versionId: versionId || undefined, signal }),
        ])
        if (signal?.aborted) return
        setClassifications(Array.isArray(clsRes?.items) ? clsRes.items : [])
        setSections(Array.isArray(secRes?.items) ? secRes.items : [])
        setGeneration(clsRes?.classifier_generation ?? secRes?.classifier_generation ?? null)
      } catch (err) {
        if (signal?.aborted || err?.name === 'AbortError') return
        setError(formatDocumentApiError(err, 'Could not load page classifications.'))
      } finally {
        if (!signal?.aborted) setLoading(false)
      }
    },
    [documentId, versionId],
  )

  useEffect(() => {
    const controller = new AbortController()
    setEditingId('')
    setReadOnlyLocked(false)
    loadData(controller.signal)
    return () => controller.abort()
  }, [loadData])

  const writeAllowed = canWrite && !readOnlyLocked

  async function handleConfirm(item) {
    if (!writeAllowed || busyId) return
    setActionError('')
    setBusyId(item.id)
    try {
      const updated = await confirmPageClassification(documentId, item.id)
      setClassifications((prev) => applyConfirmedClassification(prev, updated))
      onNotice?.(`Confirmed page ${item.page_number} as ${formatPageCategoryLabel(updated.effective_category)}.`)
    } catch (err) {
      if (err?.status === 403) setReadOnlyLocked(true)
      setActionError(formatDocumentApiError(err, 'Could not confirm page classification.'))
    } finally {
      setBusyId('')
    }
  }

  async function handleOverrideSubmit(item) {
    if (!writeAllowed || busyId) return
    const check = validateOverrideSelection(overrideCategory)
    if (!check.valid) {
      setActionError(check.error)
      return
    }
    setActionError('')
    setBusyId(item.id)
    try {
      const payload = await overridePageClassification(documentId, item.id, {
        newCategory: overrideCategory,
        reason: overrideReason.trim() || undefined,
      })
      const next = applyOverriddenClassification(classifications, payload)
      setClassifications(next.items)
      if (next.sections) setSections(next.sections)
      setEditingId('')
      setOverrideReason('')
      onNotice?.(
        `Overrode page ${item.page_number} to ${formatPageCategoryLabel(payload?.classification?.effective_category)}.`,
      )
    } catch (err) {
      if (err?.status === 403) setReadOnlyLocked(true)
      setActionError(formatDocumentApiError(err, 'Could not override page classification.'))
    } finally {
      setBusyId('')
    }
  }

  if (loading) return <LoadingState label="Loading page classifications…" />
  if (error) return <ErrorState message={error} onRetry={() => loadData()} />

  if (classifications.length === 0) {
    return (
      <EmptyState
        title="No page classifications available"
        description="Deterministic classifications are generated after the worker completes extraction for this document version."
      />
    )
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div className="boq-banner boq-banner-info">
        <div>
          <strong>Classification Overview</strong>
          {generation !== null && (
            <span className="boq-mono" style={{ marginLeft: 8, fontSize: 11.5 }}>
              gen {generation}
            </span>
          )}
          <div style={{ fontSize: 12, marginTop: 2 }}>{UNCALIBRATED_SCORE_NOTE}</div>
        </div>
        <Button variant="secondary" size="sm" onClick={() => loadData()}>
          Refresh
        </Button>
      </div>

      {actionError && <ErrorState message={actionError} />}

      {sections.length > 0 && (
        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <h3>Document Sections</h3>
              <p>Contiguous page ranges preserving multiple separate sections of the same category.</p>
            </div>
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            {sections.map((sec) => (
              <button
                key={sec.id}
                type="button"
                className="doc-section-chip"
                onClick={() => onNavigateToPage?.(sec.start_page)}
              >
                <StatusIndicator tone={formatReviewStatusTone(sec.category === 'NEEDS_REVIEW' ? 'needs_review' : 'auto')}>
                  {formatPageCategoryLabel(sec.category)}
                </StatusIndicator>
                <span className="boq-mono" style={{ fontSize: 11.5 }}>
                  {sec.start_page === sec.end_page
                    ? `p${sec.start_page}`
                    : `p${sec.start_page}–p${sec.end_page}`}
                </span>
              </button>
            ))}
          </div>
        </section>
      )}

      <section className="surface surface-pad">
        <div className="surface-head">
          <div>
            <h3>Page Classifications</h3>
            <p>Select any page number to jump to that page in the PDF viewer.</p>
          </div>
        </div>

        <div className="docs-table-wrap">
          <table className="docs-table">
            <thead>
              <tr>
                <th>Page</th>
                <th>Predicted / Effective</th>
                <th>Review</th>
                <th>Raw Score</th>
                <th>Runner-up</th>
                <th>Classifier / Reason</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {classifications.map((item) => {
                const isEditing = editingId === item.id
                const isBusy = busyId === item.id
                const evidence = Array.isArray(item.evidence) ? item.evidence : []

                return (
                  <tr key={item.id}>
                    <td>
                      <button
                        type="button"
                        className="back-link boq-mono"
                        style={{ margin: 0 }}
                        onClick={() => onNavigateToPage?.(item.page_number)}
                      >
                        p{item.page_number}
                      </button>
                    </td>
                    <td>
                      <div>
                        <StatusIndicator tone="neutral">
                          {formatPageCategoryLabel(item.effective_category)}
                        </StatusIndicator>
                      </div>
                      {item.human_override_category && (
                        <div className="boq-mono" style={{ fontSize: 11, color: 'var(--muted)', marginTop: 2 }}>
                          orig: {formatPageCategoryLabel(item.predicted_category)}
                        </div>
                      )}
                    </td>
                    <td>
                      <StatusIndicator tone={formatReviewStatusTone(item.review_status)}>
                        {item.review_status}
                      </StatusIndicator>
                    </td>
                    <td className="boq-mono" title={UNCALIBRATED_SCORE_NOTE}>
                      {formatRawScore(item.raw_score)}
                    </td>
                    <td className="boq-mono" style={{ fontSize: 11.5 }}>
                      {item.runner_up_category
                        ? `${formatPageCategoryLabel(item.runner_up_category)} (${formatRawScore(item.runner_up_score)})`
                        : '—'}
                    </td>
                    <td>
                      <div className="boq-mono" style={{ fontSize: 11 }}>
                        {item.classifier_version} · {item.classification_method}
                      </div>
                      <div style={{ fontSize: 11.5, color: 'var(--muted)', marginTop: 2 }}>
                        {item.decision_reason}
                      </div>
                      {evidence.length > 0 && (
                        <details style={{ marginTop: 4 }}>
                          <summary style={{ cursor: 'pointer', fontSize: 11 }}>
                            Evidence ({evidence.length})
                          </summary>
                          <ul style={{ margin: '4px 0 0 16px', padding: 0, fontSize: 11 }}>
                            {evidence.slice(0, 8).map((ev, i) => (
                              <li key={i}>
                                <strong>{ev.rule || ev.signal_type}</strong> (+{ev.weight ?? 0}):{' '}
                                {String(ev.excerpt || '')}
                              </li>
                            ))}
                          </ul>
                        </details>
                      )}
                    </td>
                    <td>
                      {writeAllowed ? (
                        isEditing ? (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 6, minWidth: 180 }}>
                            <select
                              aria-label={`Override category for page ${item.page_number}`}
                              value={overrideCategory}
                              onChange={(e) => setOverrideCategory(e.target.value)}
                              disabled={isBusy}
                            >
                              {PAGE_DOCUMENT_CATEGORIES.map((cat) => (
                                <option key={cat} value={cat}>
                                  {formatPageCategoryLabel(cat)}
                                </option>
                              ))}
                            </select>
                            <input
                              type="text"
                              placeholder="Reason (optional)"
                              value={overrideReason}
                              onChange={(e) => setOverrideReason(e.target.value)}
                              disabled={isBusy}
                            />
                            <div style={{ display: 'flex', gap: 6 }}>
                              <Button
                                size="sm"
                                variant="primary"
                                disabled={isBusy}
                                onClick={() => handleOverrideSubmit(item)}
                              >
                                Save
                              </Button>
                              <Button
                                size="sm"
                                variant="secondary"
                                disabled={isBusy}
                                onClick={() => setEditingId('')}
                              >
                                Cancel
                              </Button>
                            </div>
                          </div>
                        ) : (
                          <div className="boq-actions-col">
                            <Button
                              size="sm"
                              variant="secondary"
                              disabled={isBusy}
                              onClick={() => handleConfirm(item)}
                            >
                              Confirm
                            </Button>
                            <Button
                              size="sm"
                              variant="secondary"
                              disabled={isBusy}
                              onClick={() => {
                                setEditingId(item.id)
                                setOverrideCategory(item.effective_category || 'UNKNOWN')
                                setOverrideReason(item.override_reason || '')
                              }}
                            >
                              Override
                            </Button>
                          </div>
                        )
                      ) : (
                        <span style={{ fontSize: 11.5, color: 'var(--muted)' }}>Read-only</span>
                      )}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  )
}
