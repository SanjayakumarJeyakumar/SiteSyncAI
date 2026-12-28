import { useState } from 'react'
import {
  formatDocumentApiError,
  formatExactDecimal,
  validateDecimalInput,
} from '../lib/documents.js'
import { Button, ErrorState, Modal } from './ui.jsx'

export function BoqCorrectionModal({
  title,
  subtitle,
  fields,
  initialFieldName,
  getOriginalValue,
  getNormalizedValue,
  getCurrentCorrectedValue,
  onClose,
  onSubmit,
}) {
  const defaultField = fields.find((f) => f.name === initialFieldName) || fields[0]
  const [fieldName, setFieldName] = useState(defaultField.name)
  const [correctedValue, setCorrectedValue] = useState(() => {
    const existing = getCurrentCorrectedValue?.(defaultField.name)
    if (existing !== null && existing !== undefined && existing !== '') return String(existing)
    const norm = getNormalizedValue?.(defaultField.name)
    if (norm !== null && norm !== undefined && norm !== '') return String(norm)
    return ''
  })
  const [comment, setComment] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const activeField = fields.find((f) => f.name === fieldName) || fields[0]
  const origVal = getOriginalValue?.(fieldName)
  const normVal = getNormalizedValue?.(fieldName)

  function handleFieldChange(nextName) {
    setFieldName(nextName)
    setError('')
    const existing = getCurrentCorrectedValue?.(nextName)
    if (existing !== null && existing !== undefined && existing !== '') {
      setCorrectedValue(String(existing))
    } else {
      const norm = getNormalizedValue?.(nextName)
      setCorrectedValue(norm !== null && norm !== undefined && norm !== '' ? String(norm) : '')
    }
  }

  async function handleSubmit(event) {
    event.preventDefault()
    if (busy) return
    setError('')

    const trimmedComment = comment.trim()
    if (!trimmedComment) {
      setError('A review comment explaining this correction is required.')
      return
    }
    if (trimmedComment.length > 2000) {
      setError('Review comment must not exceed 2000 characters.')
      return
    }

    let finalValue = ''
    if (activeField.kind === 'decimal') {
      const check = validateDecimalInput(correctedValue, {
        maxIntDigits: activeField.maxIntDigits,
        maxScale: activeField.maxScale,
        max: activeField.max,
        label: activeField.label,
      })
      if (!check.valid) {
        setError(check.error)
        return
      }
      finalValue = check.value
    } else {
      const trimmed = correctedValue.trim()
      if (!trimmed) {
        setError(`${activeField.label} cannot be blank.`)
        return
      }
      if (activeField.maxLength && trimmed.length > activeField.maxLength) {
        setError(`${activeField.label} must not exceed ${activeField.maxLength} characters.`)
        return
      }
      finalValue = trimmed
    }

    setBusy(true)
    try {
      await onSubmit({
        fieldName: activeField.name,
        correctedValue: finalValue,
        comment: trimmedComment,
      })
      onClose()
    } catch (err) {
      setError(formatDocumentApiError(err, 'Could not save correction.'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal title={title} subtitle={subtitle} onClose={onClose} maxWidth={520}>
      <form className="form-stack" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="boq-corr-field">Field to correct</label>
          <select
            id="boq-corr-field"
            value={fieldName}
            onChange={(e) => handleFieldChange(e.target.value)}
            disabled={busy}
          >
            {fields.map((f) => (
              <option key={f.name} value={f.name}>
                {f.label}
              </option>
            ))}
          </select>
        </div>

        <div className="docs-detail-grid" style={{ marginBottom: 4 }}>
          <div className="docs-meta-card">
            <div className="docs-meta-label">Original extracted (immutable)</div>
            <div className="docs-meta-value boq-mono">{formatExactDecimal(origVal)}</div>
          </div>
          <div className="docs-meta-card">
            <div className="docs-meta-label">Normalized value (immutable)</div>
            <div className="docs-meta-value boq-mono">{formatExactDecimal(normVal)}</div>
          </div>
        </div>

        <div className="field">
          <label htmlFor="boq-corr-value">
            Corrected {activeField.label}
            {activeField.kind === 'decimal' ? ` (decimal string, max ${activeField.maxScale} dp)` : ''}
          </label>
          <input
            id="boq-corr-value"
            type="text"
            className={activeField.kind === 'decimal' ? 'boq-mono' : ''}
            value={correctedValue}
            onChange={(e) => setCorrectedValue(e.target.value)}
            placeholder={activeField.kind === 'decimal' ? 'e.g. 125.500000' : `Enter corrected ${activeField.label.toLowerCase()}`}
            disabled={busy}
          />
        </div>

        <div className="field">
          <label htmlFor="boq-corr-comment">Correction comment (required)</label>
          <textarea
            id="boq-corr-comment"
            rows={3}
            maxLength={2000}
            value={comment}
            onChange={(e) => setComment(e.target.value)}
            placeholder="Explain why this value is being corrected (recorded in append-only audit history)…"
            disabled={busy}
          />
        </div>

        {error && <ErrorState message={error} />}

        <div className="modal-actions">
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="submit" variant="primary" disabled={busy}>
            {busy ? 'Saving…' : 'Save correction'}
          </Button>
        </div>
      </form>
    </Modal>
  )
}
