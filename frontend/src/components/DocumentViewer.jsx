import { useCallback, useEffect, useMemo, useState } from 'react'
import { describeEmptyPageState } from '../lib/documentViewer.js'
import { formatDocumentApiError } from '../lib/documents.js'
import { getDocumentPages } from '../lib/documentsApi.js'
import { DocumentPdfViewer } from './DocumentPdfViewer.jsx'
import { ExtractedPageContent } from './ExtractedPageContent.jsx'
import { ExtractedTables } from './ExtractedTables.jsx'
import { PageNavigation } from './PageNavigation.jsx'
import { ErrorState, LoadingState } from './ui.jsx'

export function DocumentViewer({
  documentId,
  versionId,
  mode, // 'pdf' | 'content' | 'tables'
  selectedPage,
  onPageChange,
  outcomeCode,
  processingStatus,
  jobStatus,
  errorCode,
  attempts,
  maxAttempts,
  title,
}) {
  const [pages, setPages] = useState([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const loadPages = useCallback(
    async (signal) => {
      if (!documentId) return
      setLoading(true)
      setError('')
      try {
        const res = await getDocumentPages(documentId, {
          versionId: versionId || undefined,
          limit: 100,
          offset: 0,
          includeBlocks: false,
          signal,
        })
        if (signal?.aborted) return
        const items = Array.isArray(res?.items) ? res.items : []
        setPages(items)
        setTotal(Number(res?.total ?? items.length) || 0)
        if (items.length > 0) {
          const exists = items.some((p) => p.page_number === selectedPage)
          if (!exists) {
            onPageChange?.(items[0].page_number)
          }
        }
      } catch (err) {
        if (signal?.aborted || err?.name === 'AbortError') return
        setError(formatDocumentApiError(err, 'Could not load extracted document pages.'))
      } finally {
        if (!signal?.aborted) setLoading(false)
      }
    },
    [documentId, versionId], // intentionally keep page sync without re-fetching
  )

  useEffect(() => {
    const controller = new AbortController()
    loadPages(controller.signal)
    return () => controller.abort()
  }, [loadPages])

  const pageOptions = useMemo(
    () =>
      pages.map((p) => ({
        value: p.page_number,
        label: p.unit_label || `Page ${p.page_number}`,
      })),
    [pages],
  )

  const currentPageObj = useMemo(
    () => pages.find((p) => p.page_number === selectedPage) || pages[0] || null,
    [pages, selectedPage],
  )

  if (mode === 'pdf') {
    return (
      <DocumentPdfViewer
        documentId={documentId}
        versionId={versionId}
        pageNumber={selectedPage}
        totalPages={total || pages.length}
        pageOptions={pageOptions}
        onPageChange={onPageChange}
        title={title}
      />
    )
  }

  if (loading) return <LoadingState label="Loading extracted page content…" />
  if (error) return <ErrorState message={error} onRetry={() => loadPages()} />

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      {outcomeCode === 'BOQ_NOT_DETECTED' && mode === 'content' && (
        <div className="boq-banner boq-banner-info">
          <div>
            <strong>No BOQ detected</strong> — this is normal for non-BOQ documents (letters, drawings, specifications, contracts). Extracted page text and tables are displayed below.
          </div>
        </div>
      )}

      {pages.length > 0 && (
        <div className="docs-toolbar" style={{ justifyContent: 'flex-end', marginBottom: 0 }}>
          <PageNavigation
            currentPage={currentPageObj?.page_number || selectedPage}
            totalPages={pages.length}
            pageOptions={pageOptions}
            onChange={onPageChange}
          />
        </div>
      )}

      {mode === 'content' && (
        <ExtractedPageContent
          page={currentPageObj}
          outcomeCode={outcomeCode}
          processingStatus={processingStatus}
          jobStatus={jobStatus}
          errorCode={errorCode}
          attempts={attempts}
          maxAttempts={maxAttempts}
        />
      )}
      {mode === 'tables' && (
        <ExtractedTables
          page={currentPageObj}
          emptyState={describeEmptyPageState({
            processingStatus,
            jobStatus,
            outcomeCode,
            errorCode,
            attempts,
            maxAttempts,
          })}
        />
      )}
    </div>
  )
}
