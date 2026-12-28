import { useRef, useState } from 'react'
import {
  DOCUMENT_CATEGORIES,
  deriveDocumentTitle,
  formatDocumentApiError,
  formatFileSize,
  generateIdempotencyKey,
  validatePdfFile,
} from '../lib/documents.js'
import { uploadDocument } from '../lib/documentsApi.js'
import { Button, ErrorState, Modal } from './ui.jsx'

export function DocumentUploadModal({ projectId, onClose, onUploaded }) {
  const abortRef = useRef(null)
  const submitLockRef = useRef(false)
  const idempotencyKeyRef = useRef(generateIdempotencyKey())

  const [selectedFile, setSelectedFile] = useState(null)
  const [title, setTitle] = useState('')
  const [category, setCategory] = useState('boq')
  const [description, setDescription] = useState('')
  const [validationError, setValidationError] = useState('')
  const [submitError, setSubmitError] = useState('')
  const [uploading, setUploading] = useState(false)

  function handleFileChange(event) {
    const file = event.target.files?.[0] || null
    setSubmitError('')
    idempotencyKeyRef.current = generateIdempotencyKey()
    if (!file) {
      setSelectedFile(null)
      setValidationError('')
      return
    }
    const check = validatePdfFile(file)
    if (!check.valid) {
      setSelectedFile(null)
      setValidationError(check.error)
      return
    }
    setValidationError('')
    setSelectedFile(file)
    if (!title.trim()) {
      setTitle(deriveDocumentTitle(file.name))
    }
  }

  function handleCancel() {
    if (abortRef.current) {
      abortRef.current.abort()
      abortRef.current = null
    }
    onClose()
  }

  async function handleSubmit(event) {
    event.preventDefault()
    if (uploading || submitLockRef.current) return
    setSubmitError('')

    const check = validatePdfFile(selectedFile)
    if (!check.valid) {
      setValidationError(check.error)
      return
    }

    submitLockRef.current = true
    const controller = new AbortController()
    abortRef.current = controller
    setUploading(true)
    try {
      const result = await uploadDocument(projectId, {
        file: selectedFile,
        title: title.trim() || deriveDocumentTitle(selectedFile.name),
        category,
        description: description.trim() || null,
        idempotencyKey: idempotencyKeyRef.current,
        signal: controller.signal,
      })
      onUploaded?.(result)
      onClose()
    } catch (err) {
      if (err?.name === 'AbortError') return
      setSubmitError(formatDocumentApiError(err, 'Could not upload PDF document.'))
    } finally {
      abortRef.current = null
      submitLockRef.current = false
      setUploading(false)
    }
  }

  return (
    <Modal
      title="Upload Construction Document"
      subtitle="Upload a PDF document (max 50 MB). Extraction runs asynchronously in the standalone worker."
      onClose={handleCancel}
      maxWidth={520}
    >
      <form className="form-stack" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="doc-pdf-file">PDF file (.pdf only)</label>
          <input
            id="doc-pdf-file"
            type="file"
            accept=".pdf,application/pdf"
            onChange={handleFileChange}
            disabled={uploading}
          />
          {selectedFile && (
            <small style={{ color: 'var(--muted)' }}>
              Selected: <strong>{selectedFile.name}</strong> ({formatFileSize(selectedFile.size)})
            </small>
          )}
        </div>

        <div className="field">
          <label htmlFor="doc-title-input">Document title</label>
          <input
            id="doc-title-input"
            type="text"
            maxLength={255}
            placeholder="Prefilled from filename"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            disabled={uploading}
          />
        </div>

        <div className="field">
          <label htmlFor="doc-category-select">Category</label>
          <select
            id="doc-category-select"
            value={category}
            onChange={(e) => setCategory(e.target.value)}
            disabled={uploading}
          >
            {DOCUMENT_CATEGORIES.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <div className="field">
          <label htmlFor="doc-desc-input">Description (optional)</label>
          <textarea
            id="doc-desc-input"
            rows={2}
            placeholder="Optional scope or revision notes…"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            disabled={uploading}
          />
        </div>

        {validationError && <ErrorState message={validationError} />}
        {submitError && <ErrorState message={submitError} />}

        <div className="modal-actions">
          <Button variant="secondary" onClick={handleCancel}>
            Cancel
          </Button>
          <Button
            type="submit"
            variant="primary"
            disabled={uploading || !selectedFile || Boolean(validationError)}
          >
            {uploading ? 'Uploading PDF…' : 'Upload PDF'}
          </Button>
        </div>
      </form>
    </Modal>
  )
}
