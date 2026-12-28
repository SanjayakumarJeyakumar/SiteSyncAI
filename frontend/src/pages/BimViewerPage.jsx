import { useCallback, useEffect, useMemo, useState } from 'react'
import { BimViewport } from '../components/BimViewport.jsx'
import { BimUploadModal } from '../components/BimUploadModal.jsx'
import { BimInspectorPanel } from '../components/BimInspectorPanel.jsx'
import { BimFilterBar } from '../components/BimFilterBar.jsx'
import {
  fetchBimGeometryBuffer,
  getBimJob,
  listAllBimElementsIndex,
  listBimModels,
  listBimStoreys,
  listBimVersions,
} from '../lib/bimApi.js'
import { collectIfcClasses, filterElementIndex } from '../lib/bimSelection.js'
import { createBimJobPoller } from '../lib/bimUpload.js'
import { Button, EmptyState, ErrorState, LoadingState, StatusIndicator } from '../components/ui.jsx'

export function BimViewerPage({ projectId }) {
  const [models, setModels] = useState([])
  const [modelsLoading, setModelsLoading] = useState(true)
  const [modelsError, setModelsError] = useState('')
  const [selectedModelId, setSelectedModelId] = useState('')

  const [versions, setVersions] = useState([])
  const [versionsLoading, setVersionsLoading] = useState(false)
  const [selectedVersionId, setSelectedVersionId] = useState('')

  const [storeys, setStoreys] = useState([])
  const [elementIndex, setElementIndex] = useState(() => new Map())
  const [elementTotal, setElementTotal] = useState(0)
  const [elementsLoading, setElementsLoading] = useState(false)
  const [elementsError, setElementsError] = useState('')

  const [selection, setSelection] = useState({ versionId: '', globalId: null })

  const [glbBuffer, setGlbBuffer] = useState(null)
  const [geomLoading, setGeomLoading] = useState(false)
  const [geomError, setGeomError] = useState('')

  const [uploadOpen, setUploadOpen] = useState(false)
  const [activeJob, setActiveJob] = useState(null)
  const [refreshTick, setRefreshTick] = useState(0)

  const [storeyFilter, setStoreyFilter] = useState('')
  const [classFilter, setClassFilter] = useState('')
  const [searchQuery, setSearchQuery] = useState('')
  const [hiddenState, setHiddenState] = useState({ versionId: '', ids: new Set() })
  const [resetCameraTick, setResetCameraTick] = useState(0)

  useEffect(() => {
    if (!projectId) return undefined
    const controller = new AbortController()
    let active = true

    Promise.resolve().then(() => {
      if (!active) return
      setModelsLoading(true)
      setModelsError('')
      setModels([])
      setSelectedModelId('')
      setSelection({ versionId: '', globalId: null })
    })

    listBimModels(projectId, { signal: controller.signal })
      .then((rows) => {
        if (!active) return
        setModels(rows)
        setSelectedModelId((prev) =>
          prev && rows.some((r) => r.id === prev) ? prev : rows[0]?.id || '',
        )
      })
      .catch((err) => {
        if (!active || err.name === 'AbortError') return
        setModelsError(err.message || 'Could not load BIM models.')
      })
      .finally(() => {
        if (active && !controller.signal.aborted) setModelsLoading(false)
      })

    return () => {
      active = false
      controller.abort()
    }
  }, [projectId, refreshTick])

  useEffect(() => {
    if (!selectedModelId) {
      queueMicrotask(() => {
        setVersions([])
        setSelectedVersionId('')
        setSelection({ versionId: '', globalId: null })
      })
      return undefined
    }
    const controller = new AbortController()
    let active = true

    queueMicrotask(() => {
      if (!active) return
      setVersionsLoading(true)
      setVersions([])
      setSelectedVersionId('')
      setSelection({ versionId: '', globalId: null })
    })

    listBimVersions(selectedModelId, { signal: controller.signal })
      .then((rows) => {
        if (!active) return
        setVersions(rows)
        const activeVer = rows.find((v) => v.is_active) || rows[0]
        if (activeVer) setSelectedVersionId(activeVer.id)
      })
      .catch((err) => {
        if (!active || err.name === 'AbortError') return
        setGeomError(err.message || 'Could not load BIM versions.')
      })
      .finally(() => {
        if (active && !controller.signal.aborted) setVersionsLoading(false)
      })

    return () => {
      active = false
      controller.abort()
    }
  }, [selectedModelId])

  const activeVersion = versions.find((v) => v.id === selectedVersionId) || null
  const activeVersionId = activeVersion?.id || ''
  const activeHasGeometry = Boolean(activeVersion?.has_geometry)

  useEffect(() => {
    const controller = new AbortController()
    let active = true

    queueMicrotask(() => {
      if (!active) return
      setGlbBuffer(null)
      setGeomError('')
      setStoreys([])
      setElementIndex(new Map())
      setElementTotal(0)
      setElementsError('')
      setElementsLoading(Boolean(activeVersionId))
      setGeomLoading(Boolean(activeVersionId && activeHasGeometry))
      setSelection({ versionId: activeVersionId, globalId: null })
      setStoreyFilter('')
      setClassFilter('')
      setSearchQuery('')
      setHiddenState({ versionId: activeVersionId, ids: new Set() })
    })

    if (!activeVersionId) {
      return () => {
        active = false
        controller.abort()
      }
    }

    listBimStoreys(activeVersionId, { signal: controller.signal })
      .then((rows) => {
        if (active) setStoreys(rows)
      })
      .catch(() => {})

    listAllBimElementsIndex(activeVersionId, { signal: controller.signal })
      .then(({ index, total }) => {
        if (!active || controller.signal.aborted) return
        setElementIndex(index)
        setElementTotal(total)
      })
      .catch((err) => {
        if (!active || err.name === 'AbortError') return
        setElementsError(err.message || 'Could not load BIM element index.')
      })
      .finally(() => {
        if (active && !controller.signal.aborted) setElementsLoading(false)
      })

    if (!activeHasGeometry) {
      return () => {
        active = false
        controller.abort()
      }
    }

    fetchBimGeometryBuffer(activeVersionId, { signal: controller.signal })
      .then((buffer) => {
        if (active && !controller.signal.aborted) setGlbBuffer(buffer)
      })
      .catch((err) => {
        if (!active || err.name === 'AbortError') return
        setGeomError(err.message || 'Could not load 3D geometry.')
      })
      .finally(() => {
        if (active && !controller.signal.aborted) setGeomLoading(false)
      })

    return () => {
      active = false
      controller.abort()
    }
  }, [activeVersionId, activeHasGeometry])

  const selectedGlobalId =
    selection.versionId === activeVersionId ? selection.globalId : null

  const hiddenGlobalIds = useMemo(
    () => (hiddenState.versionId === activeVersionId ? hiddenState.ids : new Set()),
    [hiddenState, activeVersionId],
  )

  const storeysById = useMemo(
    () => new Map(storeys.map((s) => [s.id, s])),
    [storeys],
  )

  const ifcClasses = useMemo(() => collectIfcClasses(elementIndex), [elementIndex])

  const filteredElements = useMemo(
    () =>
      filterElementIndex(elementIndex, {
        storeyId: storeyFilter,
        ifcClass: classFilter,
        query: searchQuery,
      }),
    [elementIndex, storeyFilter, classFilter, searchQuery],
  )

  const handleSelectElement = useCallback(
    (globalId) => {
      setSelection({
        versionId: activeVersionId,
        globalId: globalId && elementIndex.has(globalId) ? globalId : null,
      })
    },
    [activeVersionId, elementIndex],
  )

  const handleSelectFromList = useCallback(
    (globalId) => {
      if (!globalId || !elementIndex.has(globalId)) return
      setHiddenState((prev) => {
        if (prev.versionId !== activeVersionId || !prev.ids.has(globalId)) return prev
        const next = new Set(prev.ids)
        next.delete(globalId)
        return { versionId: activeVersionId, ids: next }
      })
      setSelection({ versionId: activeVersionId, globalId })
    },
    [activeVersionId, elementIndex],
  )

  const handleToggleHidden = useCallback(
    (globalId) => {
      if (!globalId) return
      setHiddenState((prev) => {
        const base = prev.versionId === activeVersionId ? prev.ids : new Set()
        const next = new Set(base)
        if (next.has(globalId)) {
          next.delete(globalId)
        } else {
          next.add(globalId)
        }
        return { versionId: activeVersionId, ids: next }
      })
    },
    [activeVersionId],
  )

  const handleHideFiltered = useCallback(() => {
    setHiddenState((prev) => {
      const base = prev.versionId === activeVersionId ? prev.ids : new Set()
      const next = new Set(base)
      for (const el of filteredElements) {
        next.add(el.global_id)
      }
      return { versionId: activeVersionId, ids: next }
    })
    if (selectedGlobalId && filteredElements.some((el) => el.global_id === selectedGlobalId)) {
      setSelection({ versionId: activeVersionId, globalId: null })
    }
  }, [activeVersionId, filteredElements, selectedGlobalId])

  const handleShowAll = useCallback(() => {
    setHiddenState({ versionId: activeVersionId, ids: new Set() })
  }, [activeVersionId])

  const handleResetFilters = useCallback(() => {
    setStoreyFilter('')
    setClassFilter('')
    setSearchQuery('')
  }, [])

  const handleResetCamera = useCallback(() => {
    setResetCameraTick((t) => t + 1)
  }, [])

  const handleClearSelection = useCallback(() => {
    setSelection({ versionId: activeVersionId, globalId: null })
  }, [activeVersionId])

  useEffect(() => {
    const jobId = activeJob?.jobId
    const status = activeJob?.status
    if (!jobId || (status !== 'queued' && status !== 'processing')) {
      return undefined
    }

    const poller = createBimJobPoller({
      jobId,
      fetchJob: getBimJob,
      intervalMs: 4000,
      onUpdate: (job) => {
        setActiveJob((prev) =>
          prev && prev.jobId === jobId
            ? { ...prev, status: job.status, errorCode: job.error_code || null }
            : prev,
        )
      },
      onComplete: (job) => {
        setActiveJob((prev) =>
          prev && prev.jobId === jobId
            ? { ...prev, status: job.status, errorCode: job.error_code || null }
            : prev,
        )
        if (job.status === 'succeeded') {
          setRefreshTick((t) => t + 1)
          setSelectedVersionId(job.bim_model_version_id)
        }
      },
      onError: (err) => {
        setActiveJob((prev) =>
          prev && prev.jobId === jobId
            ? { ...prev, pollError: err?.message || 'Could not check job status.' }
            : prev,
        )
      },
    })

    return () => poller.dispose()
  }, [activeJob?.jobId, activeJob?.status])

  const handleUploaded = useCallback((result) => {
    setActiveJob({
      modelId: result.model_id,
      versionId: result.version_id,
      jobId: result.job_id,
      modelName: result.model_name,
      status: result.status || 'queued',
      errorCode: null,
      pollError: '',
    })
    setSelectedModelId(result.model_id)
    setRefreshTick((t) => t + 1)
  }, [])

  if (modelsLoading && models.length === 0) {
    return <LoadingState label="Loading BIM models…" />
  }
  if (modelsError) {
    return <ErrorState message={modelsError} />
  }
  if (models.length === 0) {
    return (
      <>
        <EmptyState
          title="No BIM models yet"
          description="Upload an IFC model (.ifc) to queue metadata extraction and 3D GLB generation."
          action={
            <Button variant="primary" onClick={() => setUploadOpen(true)}>
              Upload IFC Model
            </Button>
          }
        />
        {uploadOpen && (
          <BimUploadModal
            projectId={projectId}
            onClose={() => setUploadOpen(false)}
            onUploaded={handleUploaded}
          />
        )}
      </>
    )
  }

  const tone =
    activeVersion?.geometry_status === 'ready'
      ? 'ok'
      : activeVersion?.geometry_status === 'failed'
        ? 'err'
        : 'warn'

  return (
    <section className="surface surface-pad">
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center', justifyContent: 'space-between', marginBottom: 16 }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center' }}>
          <label style={{ fontSize: 13 }}>
            Model{' '}
            <select value={selectedModelId} onChange={(e) => setSelectedModelId(e.target.value)}>
              {models.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </select>
          </label>
          <label style={{ fontSize: 13 }}>
            Version{' '}
            <select
              value={selectedVersionId}
              disabled={versionsLoading || versions.length === 0}
              onChange={(e) => setSelectedVersionId(e.target.value)}
            >
              {versions.map((v) => (
                <option key={v.id} value={v.id}>
                  v{v.version_number} {v.ifc_schema ? `(${v.ifc_schema})` : ''}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
          {activeVersion && (
            <StatusIndicator tone={tone}>
              Geometry: {activeVersion.geometry_status}
            </StatusIndicator>
          )}
          <Button variant="primary" size="sm" onClick={() => setUploadOpen(true)}>
            Upload IFC Model
          </Button>
        </div>
      </div>

      {activeJob && (
        <div
          style={{
            marginBottom: 12,
            padding: '10px 14px',
            borderRadius: 8,
            border: '1px solid var(--border-subtle, #e2e0d8)',
            background:
              activeJob.status === 'failed'
                ? '#fff5f5'
                : activeJob.status === 'succeeded'
                  ? '#f2fbf5'
                  : 'var(--surface-muted, #faf9f6)',
            fontSize: 13,
          }}
        >
          <strong>{activeJob.modelName}:</strong>{' '}
          {activeJob.status === 'queued' &&
            'Upload accepted — queued and awaiting the standalone BIM worker.'}
          {activeJob.status === 'processing' && 'BIM worker is processing IFC metadata and GLB geometry…'}
          {activeJob.status === 'succeeded' && 'Processing complete. GLB geometry loaded.'}
          {activeJob.status === 'failed' &&
            `Processing failed${activeJob.errorCode ? ` (${activeJob.errorCode})` : ''}.`}
          {activeJob.pollError && ` (${activeJob.pollError})`}
        </div>
      )}

      {activeVersion && (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 20, fontSize: 13, color: 'var(--text-secondary, #5c5a52)', marginBottom: 12 }}>
          <span>Schema: {activeVersion.ifc_schema || 'Pending'}</span>
          <span>Storeys: {storeys.length || activeVersion.storey_count}</span>
          <span>
            Elements: {elementTotal || activeVersion.element_count}
            {elementsLoading ? ' (indexing…)' : ''}
          </span>
        </div>
      )}

      {elementsError && <ErrorState message={elementsError} />}
      {geomError && <ErrorState message={geomError} />}
      {geomLoading && <LoadingState label="Downloading authenticated GLB geometry…" />}

      {activeVersion && !activeVersion.has_geometry && !geomLoading && (
        <EmptyState
          title={`Geometry ${activeVersion.geometry_status}`}
          description="This BIM version does not yet have a validated GLB geometry artifact available for display."
        />
      )}

      {activeVersion?.has_geometry && glbBuffer && !geomLoading && (
        <>
          <BimFilterBar
            storeys={storeys}
            ifcClasses={ifcClasses}
            storeyId={storeyFilter}
            ifcClass={classFilter}
            query={searchQuery}
            matchCount={filteredElements.length}
            totalCount={elementIndex.size}
            hiddenCount={hiddenGlobalIds.size}
            onStoreyChange={setStoreyFilter}
            onClassChange={setClassFilter}
            onQueryChange={setSearchQuery}
            onHideFiltered={handleHideFiltered}
            onShowAll={handleShowAll}
            onResetFilters={handleResetFilters}
            onResetCamera={handleResetCamera}
          />

          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'minmax(200px, 240px) minmax(0, 1fr) minmax(240px, 300px)',
              gap: 12,
              alignItems: 'stretch',
            }}
          >
            <aside
              style={{
                border: '1px solid var(--border-subtle, #e2e0d8)',
                borderRadius: 10,
                background: 'var(--surface-muted, #faf9f6)',
                height: 520,
                overflowY: 'auto',
                padding: 8,
              }}
            >
              <div style={{ fontSize: 12, fontWeight: 600, padding: '4px 6px 8px' }}>
                Elements ({filteredElements.length})
              </div>
              {filteredElements.length === 0 ? (
                <div style={{ fontSize: 12, padding: 6, color: 'var(--text-secondary, #5c5a52)' }}>
                  No matching elements.
                </div>
              ) : (
                filteredElements.map((el) => {
                  const isSelected = el.global_id === selectedGlobalId
                  const isElHidden = hiddenGlobalIds.has(el.global_id)
                  return (
                    <button
                      key={el.global_id}
                      type="button"
                      onClick={() => handleSelectFromList(el.global_id)}
                      style={{
                        display: 'block',
                        width: '100%',
                        textAlign: 'left',
                        padding: '7px 8px',
                        marginBottom: 4,
                        borderRadius: 6,
                        border: isSelected ? '1px solid #c85a17' : '1px solid transparent',
                        background: isSelected ? '#fff3eb' : 'transparent',
                        cursor: 'pointer',
                        opacity: isElHidden ? 0.5 : 1,
                      }}
                    >
                      <div style={{ fontSize: 12, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {el.name || 'Unnamed element'}
                      </div>
                      <div style={{ fontSize: 11, color: 'var(--text-secondary, #5c5a52)' }}>
                        {el.ifc_class} · {el.global_id.slice(0, 8)}
                        {isElHidden ? ' · hidden' : ''}
                      </div>
                    </button>
                  )
                })
              )}
            </aside>

            <BimViewport
              glbBuffer={glbBuffer}
              elementIndex={elementIndex}
              selectedGlobalId={selectedGlobalId}
              hiddenGlobalIds={hiddenGlobalIds}
              resetCameraTick={resetCameraTick}
              onSelectElement={handleSelectElement}
            />

            <BimInspectorPanel
              versionId={activeVersionId}
              selectedGlobalId={selectedGlobalId}
              storeysById={storeysById}
              lengthUnitScale={activeVersion?.metadata_json?.length_unit_scale ?? null}
              isHidden={Boolean(selectedGlobalId && hiddenGlobalIds.has(selectedGlobalId))}
              onToggleHidden={handleToggleHidden}
              onClearSelection={handleClearSelection}
            />
          </div>
        </>
      )}
      {uploadOpen && (
        <BimUploadModal
          projectId={projectId}
          onClose={() => setUploadOpen(false)}
          onUploaded={handleUploaded}
        />
      )}
    </section>
  )
}
