import { useCallback, useEffect, useState } from 'react'
import '../styles/documents.css'
import {
  DOCUMENT_CATEGORIES,
  DOCUMENT_STATUS_OPTIONS,
  classifyDocumentOutcome,
  createDocumentJobPoller,
  formatCategoryLabel,
  formatDocumentApiError,
  isTerminalDocumentJobStatus,
} from '../lib/documents.js'
import {
  getDocumentDetails,
  getDocumentJobStatus,
  listDocumentVersions,
  listDocuments,
} from '../lib/documentsApi.js'
import { BoqReviewWorkspace } from '../components/BoqReviewWorkspace.jsx'
import { DocumentUploadModal } from '../components/DocumentUploadModal.jsx'
import { DocumentViewer } from '../components/DocumentViewer.jsx'
import { PageClassificationsPanel } from '../components/PageClassificationsPanel.jsx'
import { IconArrowLeft, IconFile, IconUpload } from '../components/Icons.jsx'
import {
  Button,
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  StatusIndicator,
} from '../components/ui.jsx'

const LIST_PAGE_SIZE = 15

function DocumentDetailView({
  documentId,
  initialSubTab = 'overview',
  onBack,
  onRefreshList,
  onNotice,
}) {
  const [subTab, setSubTab] = useState(initialSubTab)
  const [doc, setDoc] = useState(null)
  const [versions, setVersions] = useState([])
  const [job, setJob] = useState(null)
  const [selectedVersionId, setSelectedVersionId] = useState('')
  const [selectedPage, setSelectedPage] = useState(1)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [pollError, setPollError] = useState('')

  const loadDetail = useCallback(
    async (signal) => {
      if (!documentId) return
      setError('')
      try {
        const [det, vers] = await Promise.all([
          getDocumentDetails(documentId, { signal }),
          listDocumentVersions(documentId, { signal }),
        ])
        if (signal?.aborted) return
        setDoc(det)
        setVersions(vers || [])
        const currentVer = det?.current_version || vers?.[0] || null
        setSelectedVersionId((prev) =>
          prev && (vers || []).some((v) => v.id === prev) ? prev : currentVer?.id || '',
        )
        if (currentVer?.latest_job_id) {
          try {
            const jobData = await getDocumentJobStatus(documentId, currentVer.latest_job_id, { signal })
            if (!signal?.aborted) setJob(jobData)
          } catch (jobErr) {
            if (jobErr?.name !== 'AbortError' && !signal?.aborted) {
              setPollError(formatDocumentApiError(jobErr, 'Could not load job status.'))
            }
          }
        } else {
          setJob(null)
        }
      } catch (err) {
        if (signal?.aborted || err?.name === 'AbortError') return
        setError(formatDocumentApiError(err, 'Could not load document details.'))
      } finally {
        if (!signal?.aborted) setLoading(false)
      }
    },
    [documentId],
  )

  useEffect(() => {
    const controller = new AbortController()
    let active = true
    queueMicrotask(() => {
      if (!active) return
      setLoading(true)
      setDoc(null)
      setVersions([])
      setJob(null)
      setPollError('')
      loadDetail(controller.signal)
    })
    return () => {
      active = false
      controller.abort()
    }
  }, [loadDetail])

  // Poll non-terminal jobs only; stop cleanly on terminal status, auth errors, or unmount.
  const activeJobId = job?.id && !isTerminalDocumentJobStatus(job.status) ? job.id : ''
  useEffect(() => {
    if (!documentId || !activeJobId) return undefined
    const poller = createDocumentJobPoller({
      documentId,
      jobId: activeJobId,
      fetchJob: getDocumentJobStatus,
      intervalMs: 4000,
      onUpdate: (nextJob) => {
        setPollError('')
        setJob(nextJob)
      },
      onComplete: () => {
        loadDetail()
        onRefreshList?.()
      },
      onError: (err) => {
        setPollError(formatDocumentApiError(err, 'Status polling interrupted.'))
      },
    })
    return () => poller.dispose()
  }, [documentId, activeJobId, loadDetail, onRefreshList])

  if (loading) return <LoadingState label="Loading document details…" />
  if (error) {
    return (
      <div>
        <button type="button" className="back-link" onClick={onBack}>
          <IconArrowLeft size={14} />
          Back to documents
        </button>
        <ErrorState message={error} onRetry={() => loadDetail()} />
      </div>
    )
  }
  if (!doc) return null

  const currentVer = doc.current_version
  const activeVer = versions.find((v) => v.id === selectedVersionId) || currentVer
  const outcome = classifyDocumentOutcome({
    jobStatus: job?.status,
    processingStatus: currentVer?.processing_status,
    outcomeCode: currentVer?.outcome_code,
    errorCode: job?.error_code,
    attempts: job?.attempts,
    maxAttempts: job?.max_attempts,
  })

  return (
    <div>
      <button type="button" className="back-link" onClick={onBack}>
        <IconArrowLeft size={14} />
        Back to documents
      </button>

      <div className="surface surface-pad" style={{ marginBottom: 16 }}>
        <div className="surface-head">
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', marginBottom: 4 }}>
              <h2>{doc.title}</h2>
              <StatusIndicator tone={outcome.tone} dot>{outcome.label}</StatusIndicator>
              <StatusIndicator tone="neutral">{formatCategoryLabel(doc.category)}</StatusIndicator>
              {doc.is_archived && <StatusIndicator tone="warn">Archived</StatusIndicator>}
            </div>
            <p>{doc.description || outcome.detail}</p>
          </div>
          <Button variant="secondary" size="sm" onClick={() => loadDetail()}>
            Refresh
          </Button>
        </div>

        <div className="docs-detail-grid" style={{ marginBottom: 0 }}>
          <div className="docs-meta-card">
            <div className="docs-meta-label">Current version</div>
            <div className="docs-meta-value boq-mono">
              {currentVer ? `v${currentVer.version_number} (gen ${currentVer.published_generation})` : '—'}
            </div>
          </div>
          <div className="docs-meta-card">
            <div className="docs-meta-label">Processing / Outcome</div>
            <div className="docs-meta-value boq-mono">
              {currentVer?.outcome_code || currentVer?.processing_status || 'pending'}
            </div>
          </div>
          <div className="docs-meta-card">
            <div className="docs-meta-label">Job Attempts</div>
            <div className="docs-meta-value boq-mono">
              {job ? `${job.status} (${job.attempts}/${job.max_attempts})` : '—'}
            </div>
          </div>
          <div className="docs-meta-card">
            <div className="docs-meta-label">Uploaded</div>
            <div className="docs-meta-value">
              {new Date(doc.created_at).toLocaleString()}
            </div>
          </div>
        </div>

        {pollError && (
          <div style={{ marginTop: 12 }}>
            <ErrorState message={pollError} />
          </div>
        )}
      </div>

      <nav className="tabs" aria-label="Document detail sections">
        <button
          type="button"
          className={`tab-btn ${subTab === 'overview' ? 'active' : ''}`}
          onClick={() => setSubTab('overview')}
        >
          Details & Versions <span className="tab-count tabular">{versions.length}</span>
        </button>
        <button
          type="button"
          className={`tab-btn ${subTab === 'pdf' ? 'active' : ''}`}
          onClick={() => setSubTab('pdf')}
        >
          Original PDF
        </button>
        <button
          type="button"
          className={`tab-btn ${subTab === 'content' ? 'active' : ''}`}
          onClick={() => setSubTab('content')}
        >
          Extracted Content
        </button>
        <button
          type="button"
          className={`tab-btn ${subTab === 'tables' ? 'active' : ''}`}
          onClick={() => setSubTab('tables')}
        >
          Tables
        </button>
        <button
          type="button"
          className={`tab-btn ${subTab === 'classifications' ? 'active' : ''}`}
          onClick={() => setSubTab('classifications')}
        >
          Classifications
        </button>
        <button
          type="button"
          className={`tab-btn ${subTab === 'boq' ? 'active' : ''}`}
          onClick={() => setSubTab('boq')}
        >
          BOQ Review
        </button>
      </nav>

      {subTab === 'overview' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {job && job.page_summary?.length > 0 && (
            <section className="surface surface-pad">
              <div className="surface-head">
                <div>
                  <h3>Page Processing Summary</h3>
                  <p>Sanitized per-page extraction metrics for job {String(job.id).slice(0, 8)}…</p>
                </div>
              </div>
              <div className="docs-table-wrap">
                <table className="docs-table">
                  <thead>
                    <tr>
                      <th>Page</th>
                      <th>Status</th>
                      <th>Content / Regions</th>
                      <th>Tables</th>
                      <th>Error Code</th>
                    </tr>
                  </thead>
                  <tbody>
                    {job.page_summary.map((pg) => (
                      <tr key={pg.page_number}>
                        <td className="boq-mono">{pg.page_number}</td>
                        <td>{pg.status}</td>
                        <td className="boq-mono">
                          {typeof pg.raw_region_count === 'number'
                            ? `${pg.raw_region_count} OCR regions`
                            : typeof pg.text_char_count === 'number'
                              ? `${pg.text_char_count} chars (${pg.text_element_count ?? 0} blocks)`
                              : '—'}
                        </td>
                        <td className="boq-mono">
                          {typeof pg.table_count === 'number'
                            ? `${pg.table_count} (${pg.table_cell_count ?? 0} cells)`
                            : '—'}
                        </td>
                        <td className="boq-mono">{pg.error_code || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          <section className="surface surface-pad">
            <div className="surface-head">
              <div>
                <h3>Version History</h3>
                <p>Select a version to inspect its BOQ extraction results.</p>
              </div>
            </div>
            <div className="docs-table-wrap">
              <table className="docs-table">
                <thead>
                  <tr>
                    <th>Version</th>
                    <th>Status / Outcome</th>
                    <th>Generation</th>
                    <th>SHA-256</th>
                    <th>Created</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {versions.map((ver) => {
                    const vm = classifyDocumentOutcome({
                      processingStatus: ver.processing_status,
                      outcomeCode: ver.outcome_code,
                    })
                    return (
                      <tr key={ver.id}>
                        <td className="boq-mono">
                          v{ver.version_number}
                          {ver.is_active && (
                            <span style={{ marginLeft: 6 }}>
                              <StatusIndicator tone="accent">Active</StatusIndicator>
                            </span>
                          )}
                        </td>
                        <td>
                          <StatusIndicator tone={vm.tone}>{vm.label}</StatusIndicator>
                          {ver.outcome_code && (
                            <div className="boq-mono" style={{ fontSize: 10.5, color: 'var(--muted)', marginTop: 2 }}>
                              {ver.outcome_code}
                            </div>
                          )}
                        </td>
                        <td className="boq-mono">{ver.published_generation}</td>
                        <td className="boq-mono" title={ver.sha256}>
                          {String(ver.sha256).slice(0, 12)}…
                        </td>
                        <td>{new Date(ver.created_at).toLocaleString()}</td>
                        <td>
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => {
                              setSelectedVersionId(ver.id)
                              setSubTab('boq')
                            }}
                          >
                            View BOQ
                          </Button>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      )}

      {(subTab === 'pdf' || subTab === 'content' || subTab === 'tables') && (
        <div>
          {versions.length > 1 && (
            <div className="docs-toolbar">
              <label htmlFor="viewer-version-select" style={{ fontSize: 12, color: 'var(--muted)' }}>
                Version:
              </label>
              <select
                id="viewer-version-select"
                value={activeVer?.id || ''}
                onChange={(e) => {
                  setSelectedVersionId(e.target.value)
                  setSelectedPage(1)
                }}
              >
                {versions.map((v) => (
                  <option key={v.id} value={v.id}>
                    v{v.version_number} — {v.outcome_code || v.processing_status}
                  </option>
                ))}
              </select>
            </div>
          )}
          <DocumentViewer
            documentId={doc.id}
            versionId={activeVer?.id || undefined}
            mode={subTab}
            selectedPage={selectedPage}
            onPageChange={setSelectedPage}
            outcomeCode={activeVer?.outcome_code || currentVer?.outcome_code}
            processingStatus={activeVer?.processing_status || currentVer?.processing_status}
            jobStatus={job && activeVer?.id === currentVer?.id ? job.status : undefined}
            errorCode={job && activeVer?.id === currentVer?.id ? job.error_code : undefined}
            attempts={job && activeVer?.id === currentVer?.id ? job.attempts : undefined}
            maxAttempts={job && activeVer?.id === currentVer?.id ? job.max_attempts : undefined}
            title={doc.title}
          />
        </div>
      )}

      {subTab === 'classifications' && (
        <div>
          {versions.length > 1 && (
            <div className="docs-toolbar">
              <label htmlFor="cls-version-select" style={{ fontSize: 12, color: 'var(--muted)' }}>
                Version:
              </label>
              <select
                id="cls-version-select"
                value={activeVer?.id || ''}
                onChange={(e) => {
                  setSelectedVersionId(e.target.value)
                  setSelectedPage(1)
                }}
              >
                {versions.map((v) => (
                  <option key={v.id} value={v.id}>
                    v{v.version_number} — {v.outcome_code || v.processing_status}
                  </option>
                ))}
              </select>
            </div>
          )}
          <PageClassificationsPanel
            key={`${doc.id}-${activeVer?.id || 'current'}-cls`}
            documentId={doc.id}
            versionId={activeVer?.id || undefined}
            onNavigateToPage={(pg) => {
              setSelectedPage(pg)
              setSubTab('pdf')
            }}
            onNotice={onNotice}
          />
        </div>
      )}

      {subTab === 'boq' && (
        <div>
          {versions.length > 1 && (
            <div className="docs-toolbar">
              <label htmlFor="boq-version-select" style={{ fontSize: 12, color: 'var(--muted)' }}>
                Version:
              </label>
              <select
                id="boq-version-select"
                value={activeVer?.id || ''}
                onChange={(e) => setSelectedVersionId(e.target.value)}
              >
                {versions.map((v) => (
                  <option key={v.id} value={v.id}>
                    v{v.version_number} — {v.outcome_code || v.processing_status}
                  </option>
                ))}
              </select>
            </div>
          )}
          <BoqReviewWorkspace
            key={`${doc.id}-${activeVer?.id || 'current'}`}
            documentId={doc.id}
            versionId={activeVer?.id || undefined}
            onNotice={onNotice}
          />
        </div>
      )}
    </div>
  )
}

export function DocumentsPage({ project, user, onNotice }) {
  const projectId = project?.id || ''
  const [items, setItems] = useState([])
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const [categoryFilter, setCategoryFilter] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [archiveFilter, setArchiveFilter] = useState('all')

  const [uploadOpen, setUploadOpen] = useState(false)
  const [selectedDocId, setSelectedDocId] = useState('')
  const [initialSubTab, setInitialSubTab] = useState('overview')
  const [refreshTick, setRefreshTick] = useState(0)

  const isOwner = Boolean(user?.id && project?.owner_id && user.id === project.owner_id)

  const loadList = useCallback(
    async (signal) => {
      if (!projectId) return
      setLoading(true)
      setError('')
      try {
        const isArchivedParam =
          archiveFilter === 'archived' ? true : archiveFilter === 'active' ? false : undefined
        const data = await listDocuments(projectId, {
          limit: LIST_PAGE_SIZE,
          offset,
          category: categoryFilter || undefined,
          status: statusFilter || undefined,
          isArchived: isArchivedParam,
          signal,
        })
        if (signal?.aborted) return
        setItems(data.items || [])
        setTotal(data.total || 0)
      } catch (err) {
        if (signal?.aborted || err?.name === 'AbortError') return
        setError(formatDocumentApiError(err, 'Could not load project documents.'))
      } finally {
        if (!signal?.aborted) setLoading(false)
      }
    },
    [projectId, offset, categoryFilter, statusFilter, archiveFilter],
  )

  useEffect(() => {
    const controller = new AbortController()
    let active = true
    queueMicrotask(() => {
      if (!active) return
      loadList(controller.signal)
    })
    return () => {
      active = false
      controller.abort()
    }
  }, [loadList, refreshTick])

  if (!projectId) {
    return (
      <EmptyState
        icon={<IconFile size={20} />}
        title="Select a project"
        description="Choose a project to view uploaded documents and BOQ extractions."
      />
    )
  }

  if (selectedDocId) {
    return (
      <DocumentDetailView
        key={`${selectedDocId}-${initialSubTab}`}
        documentId={selectedDocId}
        initialSubTab={initialSubTab}
        onBack={() => setSelectedDocId('')}
        onRefreshList={() => setRefreshTick((t) => t + 1)}
        onNotice={onNotice}
      />
    )
  }

  return (
    <section className="surface surface-pad">
      <div className="surface-head">
        <div>
          <h2>Project Documents & BOQ</h2>
          <p>
            Upload PDF documents for asynchronous extraction, inspect outcomes, and review BOQ line items.
            {isOwner ? ' You are the project owner.' : ' Write permissions are verified by the server.'}
          </p>
        </div>
        <Button variant="primary" size="sm" onClick={() => setUploadOpen(true)}>
          <IconUpload size={14} />
          Upload PDF
        </Button>
      </div>

      <div className="docs-toolbar">
        <select
          aria-label="Filter by category"
          value={categoryFilter}
          onChange={(e) => {
            setCategoryFilter(e.target.value)
            setOffset(0)
          }}
        >
          <option value="">All categories</option>
          {DOCUMENT_CATEGORIES.map((c) => (
            <option key={c.value} value={c.value}>
              {c.label}
            </option>
          ))}
        </select>

        <select
          aria-label="Filter by processing status"
          value={statusFilter}
          onChange={(e) => {
            setStatusFilter(e.target.value)
            setOffset(0)
          }}
        >
          <option value="">All statuses</option>
          {DOCUMENT_STATUS_OPTIONS.map((s) => (
            <option key={s.value} value={s.value}>
              {s.label}
            </option>
          ))}
        </select>

        <select
          aria-label="Filter by archive state"
          value={archiveFilter}
          onChange={(e) => {
            setArchiveFilter(e.target.value)
            setOffset(0)
          }}
        >
          <option value="all">Active & archived</option>
          <option value="active">Active only</option>
          <option value="archived">Archived only</option>
        </select>

        <Button variant="ghost" size="sm" onClick={() => setRefreshTick((t) => t + 1)}>
          Refresh
        </Button>
      </div>

      {loading ? (
        <LoadingState label="Loading project documents…" />
      ) : error ? (
        <ErrorState message={error} onRetry={() => setRefreshTick((t) => t + 1)} />
      ) : items.length === 0 ? (
        <EmptyState
          icon={<IconFile size={20} />}
          title="No documents found"
          description="Upload a construction PDF (such as a BOQ or specification) to start extraction."
          action={
            <Button variant="primary" size="sm" onClick={() => setUploadOpen(true)}>
              <IconUpload size={14} />
              Upload first PDF
            </Button>
          }
        />
      ) : (
        <>
          <div className="docs-table-wrap">
            <table className="docs-table">
              <thead>
                <tr>
                  <th>Document</th>
                  <th>Category</th>
                  <th>Version</th>
                  <th>Outcome</th>
                  <th>Uploaded</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {items.map((doc) => {
                  const outcome = classifyDocumentOutcome({
                    processingStatus: doc.processing_status,
                    outcomeCode: doc.outcome_code,
                  })
                  return (
                    <tr key={doc.id}>
                      <td>
                        <strong>{doc.title}</strong>
                        {doc.description && (
                          <div style={{ fontSize: 11.5, color: 'var(--muted)' }}>{doc.description}</div>
                        )}
                      </td>
                      <td>{formatCategoryLabel(doc.category)}</td>
                      <td className="boq-mono">
                        {doc.current_version_number ? `v${doc.current_version_number}` : '—'}
                      </td>
                      <td>
                        <StatusIndicator tone={outcome.tone} dot>{outcome.label}</StatusIndicator>
                        {doc.outcome_code && (
                          <div className="boq-mono" style={{ fontSize: 10.5, color: 'var(--muted)', marginTop: 2 }}>
                            {doc.outcome_code}
                          </div>
                        )}
                      </td>
                      <td>{new Date(doc.created_at).toLocaleDateString()}</td>
                      <td>
                        <div className="boq-actions-col">
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => {
                              setInitialSubTab('overview')
                              setSelectedDocId(doc.id)
                            }}
                          >
                            Open
                          </Button>
                          <Button
                            variant="primary"
                            size="sm"
                            onClick={() => {
                              setInitialSubTab('boq')
                              setSelectedDocId(doc.id)
                            }}
                          >
                            Review BOQ
                          </Button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>

          <div className="docs-pagination">
            <span>
              Showing {offset + 1}–{Math.min(offset + items.length, total)} of {total}
            </span>
            <div style={{ display: 'flex', gap: 8 }}>
              <Button
                variant="secondary"
                size="sm"
                disabled={offset === 0 || loading}
                onClick={() => setOffset((prev) => Math.max(0, prev - LIST_PAGE_SIZE))}
              >
                Previous
              </Button>
              <Button
                variant="secondary"
                size="sm"
                disabled={offset + items.length >= total || loading}
                onClick={() => setOffset((prev) => prev + LIST_PAGE_SIZE)}
              >
                Next
              </Button>
            </div>
          </div>
        </>
      )}

      {uploadOpen && (
        <DocumentUploadModal
          projectId={projectId}
          onClose={() => setUploadOpen(false)}
          onUploaded={(result) => {
            setOffset(0)
            setRefreshTick((t) => t + 1)
            const msg = result.idempotent_replay
              ? 'Upload replayed idempotently (existing job returned).'
              : result.duplicate_content_warning
                ? 'PDF uploaded and queued (duplicate SHA-256 detected in this project).'
                : 'PDF uploaded and queued for processing.'
            onNotice?.({ tone: result.duplicate_content_warning ? 'warn' : 'success', message: msg })
          }}
        />
      )}
    </section>
  )
}

export function DocumentsModulePage({
  projects,
  selectedProject,
  onSelectProject,
  user,
  onNotice,
  onGoToProjects,
}) {
  return (
    <div>
      <PageHeader
        eyebrow="Document Intelligence"
        title="Documents & BOQ Review"
        description="Upload construction PDFs, track asynchronous extraction status, and perform auditable BOQ review."
        actions={
          projects.length > 0 && (
            <select
              aria-label="Select project"
              value={selectedProject?.id || ''}
              onChange={(e) => onSelectProject(e.target.value)}
              style={{
                height: 36,
                padding: '0 10px',
                border: '1px solid var(--border)',
                borderRadius: 'var(--radius-sm)',
                background: 'var(--surface)',
              }}
            >
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.project_name}
                </option>
              ))}
            </select>
          )
        }
      />
      {projects.length === 0 ? (
        <EmptyState
          icon={<IconFile size={20} />}
          title="No projects yet"
          description="Create a project before uploading documents."
          action={
            <Button variant="primary" size="sm" onClick={onGoToProjects}>
              Go to projects
            </Button>
          }
        />
      ) : (
        <DocumentsPage
          key={selectedProject?.id || 'none'}
          project={selectedProject}
          user={user}
          onNotice={onNotice}
        />
      )}
    </div>
  )
}
