import { useRef, useState } from 'react'
import {
  deriveModelNameFromFilename,
  formatFileSize,
  validateIfcFile,
} from '../lib/bimUpload.js'
import { uploadBimModel } from '../lib/bimApi.js'
import { Button, ErrorState, Modal } from './ui.jsx'

export function BimUploadModal({ projectId, onClose, onUploaded }) {
  const fileInputRef = useRef(null)
  const abortRef = useRef(null)

  const [selectedFile, setSelectedFile] = useState(null)
  const [modelName, setModelName] = useState('')
  const [description, setDescription] = useState('')
  const [validationError, setValidationError] = useState('')
  const [submitError, setSubmitError] = useState('')
  const [uploading, setUploading] = useState(false)

  function handleFileChange(event) {
    const file = event.target.files?.[0] || null
    setSubmitError('')
    if (!file) {
      setSelectedFile(null)
      setValidationError('')
      return
    }
    const check = validateIfcFile(file)
    if (!check.valid) {
      setSelectedFile(null)
      setValidationError(check.error)
      return
    }
    setValidationError('')
    setSelectedFile(file)
    if (!modelName.trim()) {
      setModelName(deriveModelNameFromFilename(file.name))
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
    if (uploading) return
    setSubmitError('')

    const check = validateIfcFile(selectedFile)
    if (!check.valid) {
      setValidationError(check.error)
      return
    }

    const controller = new AbortController()
    abortRef.current = controller
    setUploading(true)
    try {
      const result = await uploadBimModel(projectId, {
        file: selectedFile,
        name: modelName.trim() || deriveModelNameFromFilename(selectedFile.name),
        description: description.trim() || null,
        signal: controller.signal,
      })
      onUploaded({
        ...result,
        model_name: modelName.trim() || deriveModelNameFromFilename(selectedFile.name),
      })
      onClose()
    } catch (err) {
      if (err?.name === 'AbortError') return
      const status = err?.status
      if (status === 401) {
        setSubmitError('Your session has expired. Please sign in again.')
      } else if (status === 403) {
        setSubmitError('You do not have permission to upload IFC models to this project.')
      } else if (status === 413) {
        setSubmitError('The IFC file exceeds the server upload size limit.')
      } else {
        setSubmitError(err?.message || 'Could not upload IFC model.')
      }
    } finally {
      abortRef.current = null
      setUploading(false)
    }
  }

  return (
    <Modal
      title="Upload IFC Model"
      subtitle="Upload an .ifc building model (max 200 MB). Processing runs asynchronously in the BIM worker."
      onClose={handleCancel}
      maxWidth={500}
    >
      <form className="form-stack" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="bim-ifc-file">IFC file (.ifc only)</label>
          <input
            ref={fileInputRef}
            id="bim-ifc-file"
            type="file"
            accept=".ifc"
            onChange={handleFileChange}
            disabled={uploading}
          />
          {selectedFile && (
            <div style={{ fontSize: 12, color: 'var(--text-secondary, #5c5a52)', marginTop: 4 }}>
              Selected: <strong>{selectedFile.name}</strong> ({formatFileSize(selectedFile.size)})
            </div>
          )}
        </div>

        <div className="field">
          <label htmlFor="bim-model-name">Model name</label>
          <input
            id="bim-model-name"
            type="text"
            maxLength={255}
            placeholder="Prefilled from filename"
            value={modelName}
            onChange={(e) => setModelName(e.target.value)}
            disabled={uploading}
          />
        </div>

        <div className="field">
          <label htmlFor="bim-model-desc">Description (optional)</label>
          <textarea
            id="bim-model-desc"
            rows={2}
            placeholder="Optional notes about this model…"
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
            {uploading ? 'Uploading…' : 'Upload IFC Model'}
          </Button>
        </div>
      </form>
    </Modal>
  )
}
