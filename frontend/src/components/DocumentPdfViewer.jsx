import { useEffect, useState } from 'react'
import { formatDocumentApiError } from '../lib/documents.js'
import { getDocumentFile } from '../lib/documentsApi.js'
import { PageNavigation } from './PageNavigation.jsx'
import { Button, ErrorState, LoadingState } from './ui.jsx'

export function DocumentPdfViewer({
  documentId,
  versionId,
  pageNumber = 1,
  totalPages = 0,
  pageOptions = [],
  onPageChange,
  title = 'Uploaded PDF',
}) {
  const [blobUrl, setBlobUrl] = useState('')
  const [filename, setFilename] = useState('document.pdf')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [reloadTick, setReloadTick] = useState(0)

  useEffect(() => {
    if (!documentId) return undefined
    const controller = new AbortController()
    let objectUrl = ''
    let cancelled = false

    queueMicrotask(() => {
      if (cancelled) return
      setLoading(true)
      setError('')
    })

    getDocumentFile(documentId, { versionId: versionId || undefined, signal: controller.signal })
      .then(({ blob, filename: serverName }) => {
        if (cancelled) return
        objectUrl = URL.createObjectURL(blob)
        setBlobUrl(objectUrl)
        setFilename(serverName || 'document.pdf')
        setLoading(false)
      })
      .catch((err) => {
        if (cancelled || err?.name === 'AbortError') return
        setBlobUrl('')
        setError(formatDocumentApiError(err, 'Could not load PDF preview.'))
        setLoading(false)
      })

    return () => {
      cancelled = true
      controller.abort()
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [documentId, versionId, reloadTick])

  function handleDownload() {
    if (!blobUrl) return
    const link = document.createElement('a')
    link.href = blobUrl
    link.download = filename
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
  }

  const iframeSrc = blobUrl ? `${blobUrl}#page=${Math.max(1, Number(pageNumber) || 1)}` : ''

  return (
    <section className="surface surface-pad">
      <div className="surface-head">
        <div>
          <h3>Original PDF</h3>
          <p>
            Browser-native PDF preview for <strong>{filename}</strong>. No external PDF packages or raw paths exposed.
          </p>
        </div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <PageNavigation
            currentPage={pageNumber}
            totalPages={totalPages}
            pageOptions={pageOptions}
            onChange={onPageChange}
            disabled={loading || Boolean(error)}
          />
          <Button variant="secondary" size="sm" onClick={handleDownload} disabled={!blobUrl}>
            Download PDF
          </Button>
        </div>
      </div>

      {loading && <LoadingState label="Loading PDF document…" />}
      {!loading && error && (
        <ErrorState message={error} onRetry={() => setReloadTick((n) => n + 1)} />
      )}
      {!loading && !error && iframeSrc && (
        <div className="doc-pdf-frame-wrap">
          <iframe
            key={iframeSrc}
            title={title}
            src={iframeSrc}
            className="doc-pdf-frame"
          />
        </div>
      )}
    </section>
  )
}
