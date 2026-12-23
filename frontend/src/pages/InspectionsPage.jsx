import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  getImageAnalysis,
  getProjectJobStatus,
  isAbortError,
  projectImageUrl,
  PROMPT_PROFILE_OPTIONS,
  uploadInspectionImage,
} from '../lib/api.js'
import {
  createAnalysisState,
  resolveEffectiveAnalysisState,
  runGuardedAnalysisFetch,
} from '../lib/analysis.js'
import {
  buildJobsSnapshot,
  createInferenceJobManager,
  createUploadQueueItems,
  getJobPresentation,
  JOB_STATUSES,
  normalizeUploadAcceptedResponse,
  reconcileUploadQueueAfterBatch,
  shouldResetZoneFilterForUpload,
} from '../lib/inferenceJobs.js'
import { loadStoredJobsForProject } from '../lib/jobStorage.js'
import { mergeProjectRecords } from '../lib/records.js'
import { ImageViewer } from '../components/ImageViewer.jsx'
import {
  IconImage,
  IconPin,
  IconSearch,
  IconUpload,
} from '../components/Icons.jsx'
import {
  Button,
  EmptyState,
  ErrorState,
  FilterBar,
  LoadingState,
  PageHeader,
  StatusIndicator,
} from '../components/ui.jsx'

function Thumb({ projectId, imageId, alt }) {
  const [failed, setFailed] = useState(false)
  if (failed) {
    return (
      <div className="thumb thumb-fallback" aria-label={alt}>
        <IconImage size={16} />
      </div>
    )
  }
  return (
    <img
      className="thumb"
      src={projectImageUrl(projectId, imageId, 'original')}
      alt={alt}
      loading="lazy"
      onError={() => setFailed(true)}
    />
  )
}

export function InspectionsWorkspace({
  projectId,
  zones,
  zonesError,
  images = [],
  inspections,
  inspectionsLoading,
  inspectionsError,
  initialZoneId = '',
  initialInspectionId = null,
  showUploadDefault = false,
  onRetryInspections,
  onUploadComplete,
  onShowOnMap,
}) {
  const records = useMemo(
    () => mergeProjectRecords(inspections, images),
    [inspections, images],
  )
  const legacyCount = useMemo(
    () => records.filter((item) => item.recordType === 'legacy_image').length,
    [records],
  )

  const [zoneFilter, setZoneFilter] = useState(initialZoneId || 'all')
  const [search, setSearch] = useState('')
  const [selectedId, setSelectedId] = useState(initialInspectionId)
  const analysisRequestRef = useRef(0)
  const analysisAbortRef = useRef(null)
  const [analysisState, setAnalysisState] = useState(() => createAnalysisState())

  // Async inference job polling state (scoped to current projectId, restored from sessionStorage)
  const jobManagerRef = useRef(null)
  const uploadAbortRef = useRef(null)
  const selectedImageIdRef = useRef(null)
  const onUploadCompleteRef = useRef(onUploadComplete)
  const loadAnalysisRef = useRef(null)
  const [jobsSnapshot, setJobsSnapshot] = useState(() =>
    buildJobsSnapshot(projectId, loadStoredJobsForProject(projectId)),
  )

  // Upload state
  const fileInputRef = useRef(null)
  const [uploadOpen, setUploadOpen] = useState(showUploadDefault || records.length === 0)
  const [files, setFiles] = useState([])
  const [uploadZoneId, setUploadZoneId] = useState(initialZoneId || '')
  const [promptProfile, setPromptProfile] = useState('general')
  const [notes, setNotes] = useState('')
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState('')
  const [batchResults, setBatchResults] = useState([])

  const loadAnalysis = useCallback(
    async (imageId, analysisUrl = null) => {
      if (analysisAbortRef.current) {
        analysisAbortRef.current.abort()
        analysisAbortRef.current = null
      }
      if (!imageId) {
        analysisRequestRef.current += 1
        setAnalysisState(createAnalysisState())
        return
      }
      const controller = new AbortController()
      analysisAbortRef.current = controller
      const requestId = analysisRequestRef.current + 1
      analysisRequestRef.current = requestId
      try {
        await runGuardedAnalysisFetch({
          requestId,
          getCurrentRequestId: () => analysisRequestRef.current,
          fetcher: (id, options) =>
            getImageAnalysis(projectId, id, {
              signal: options?.signal,
              url: analysisUrl,
            }),
          imageId,
          signal: controller.signal,
          onState: setAnalysisState,
        })
      } finally {
        if (analysisAbortRef.current === controller) {
          analysisAbortRef.current = null
        }
      }
    },
    [projectId],
  )

  useEffect(() => {
    onUploadCompleteRef.current = onUploadComplete
    loadAnalysisRef.current = loadAnalysis
  }, [onUploadComplete, loadAnalysis])

  useEffect(() => {
    const manager = createInferenceJobManager({
      fetchJobStatus: getProjectJobStatus,
      onJobsChange: (snapshot) => {
        setJobsSnapshot(snapshot)
      },
      onJobSucceeded: async (job) => {
        await onUploadCompleteRef.current?.()
        if (selectedImageIdRef.current === job.image_id) {
          await loadAnalysisRef.current?.(job.image_id, job.artifacts?.analysis_url || null)
        }
      },
    })
    manager.setActiveProject(projectId)
    jobManagerRef.current = manager

    return () => {
      if (uploadAbortRef.current) {
        uploadAbortRef.current.abort()
        uploadAbortRef.current = null
      }
      if (analysisAbortRef.current) {
        analysisAbortRef.current.abort()
        analysisAbortRef.current = null
      }
      if (jobManagerRef.current === manager) {
        jobManagerRef.current = null
      }
      manager.dispose()
    }
  }, [projectId])

  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase()
    return records.filter((item) => {
      if (zoneFilter === 'unassigned' && item.zone_id != null) return false
      if (zoneFilter === 'legacy' && item.recordType !== 'legacy_image') return false
      if (
        zoneFilter !== 'all' &&
        zoneFilter !== 'unassigned' &&
        zoneFilter !== 'legacy' &&
        item.zone_id !== zoneFilter
      ) {
        return false
      }
      if (!query) return true
      return [item.original_filename, item.zone_name, item.notes]
        .filter(Boolean)
        .some((value) => value.toLowerCase().includes(query))
    })
  }, [records, zoneFilter, search])

  const selected = useMemo(
    () => filtered.find((item) => item.id === selectedId) || null,
    [filtered, selectedId],
  )
  const selectedImageId = selected?.image_id || null
  const selectedJob = selectedImageId ? (jobsSnapshot.byImageId[selectedImageId] || null) : null
  const selectedJobPresentation = getJobPresentation(selectedJob)
  const effectiveAnalysisState = useMemo(
    () =>
      resolveEffectiveAnalysisState({
        analysisState,
        selectedImageId,
        selectedJob,
      }),
    [analysisState, selectedImageId, selectedJob],
  )

  useEffect(() => {
    selectedImageIdRef.current = selectedImageId
  }, [selectedImageId])

  useEffect(() => {
    if (analysisAbortRef.current) {
      analysisAbortRef.current.abort()
      analysisAbortRef.current = null
    }
    if (!selectedImageId) {
      analysisRequestRef.current += 1
      return undefined
    }

    const trackedJob = jobManagerRef.current?.getJobByImageId(selectedImageId) || null
    if (trackedJob && trackedJob.status !== JOB_STATUSES.SUCCEEDED) {
      analysisRequestRef.current += 1
      return undefined
    }

    const requestId = analysisRequestRef.current + 1
    analysisRequestRef.current = requestId
    const controller = new AbortController()
    analysisAbortRef.current = controller
    let cancelled = false
    getImageAnalysis(projectId, selectedImageId, {
      signal: controller.signal,
      url: trackedJob?.artifacts?.analysis_url || null,
    })
      .then((data) => {
        if (!cancelled && analysisRequestRef.current === requestId) {
          setAnalysisState(createAnalysisState({ loading: false, error: '', data, imageId: selectedImageId }))
        }
      })
      .catch((err) => {
        if (isAbortError(err) || controller.signal.aborted) {
          return
        }
        if (!cancelled && analysisRequestRef.current === requestId) {
          setAnalysisState(
            createAnalysisState({
              loading: false,
              error: err?.message || 'Saved analysis could not be loaded.',
              data: null,
              imageId: selectedImageId,
            }),
          )
        }
      })
      .finally(() => {
        if (analysisAbortRef.current === controller) {
          analysisAbortRef.current = null
        }
      })
    return () => {
      cancelled = true
      controller.abort()
      if (analysisAbortRef.current === controller) {
        analysisAbortRef.current = null
      }
      if (analysisRequestRef.current === requestId) {
        analysisRequestRef.current += 1
      }
    }
  }, [projectId, selectedImageId])

  function handleFilePick(event) {
    const picked = createUploadQueueItems(event.target.files)
    setFiles(picked)
    setUploadError('')
    event.target.value = ''
  }

  async function handleUpload(event) {
    event.preventDefault()
    if (!files.length) return
    if (uploadAbortRef.current) {
      uploadAbortRef.current.abort()
    }
    const uploadController = new AbortController()
    uploadAbortRef.current = uploadController
    const uploadProjectId = projectId

    setUploading(true)
    setUploadError('')
    setBatchResults([])

    const outcomes = []
    let lastCreatedInspectionId = null
    let lastCreatedImageId = null
    let lastCreatedZoneId = null
    for (const queueItem of files) {
      if (uploadController.signal.aborted) break
      try {
        const res = await uploadInspectionImage({
          projectId: uploadProjectId,
          file: queueItem.file,
          zoneId: uploadZoneId,
          notes,
          promptProfile,
          idempotencyKey: queueItem.idempotencyKey,
          signal: uploadController.signal,
        })
        if (uploadController.signal.aborted) break
        const accepted = normalizeUploadAcceptedResponse(res)
        jobManagerRef.current?.trackAcceptedUpload(accepted)
        outcomes.push({
          ok: true,
          queueItemId: queueItem.id,
          filename: queueItem.file.name,
          data: accepted,
        })
        lastCreatedInspectionId = accepted.inspection_id
        lastCreatedImageId = accepted.image_id
        lastCreatedZoneId = accepted.zone_id ?? null
        setBatchResults([...outcomes])
      } catch (err) {
        if (isAbortError(err) || uploadController.signal.aborted) break
        outcomes.push({
          ok: false,
          queueItemId: queueItem.id,
          filename: queueItem.file.name,
          error: err.message || 'Upload failed.',
        })
        setBatchResults([...outcomes])
      }
    }

    if (uploadAbortRef.current === uploadController) {
      uploadAbortRef.current = null
    }
    if (uploadController.signal.aborted) {
      setUploading(false)
      return
    }

    const anySuccess = outcomes.some((item) => item.ok)
    const failures = outcomes.filter((item) => !item.ok)
    setFiles((current) => reconcileUploadQueueAfterBatch(current, outcomes))
    if (anySuccess) {
      if (failures.length === 0) {
        setNotes('')
      }
      await onUploadComplete()
      if (!uploadController.signal.aborted && lastCreatedInspectionId) {
        if (shouldResetZoneFilterForUpload({ zoneFilter, uploadedZoneId: lastCreatedZoneId })) {
          setZoneFilter('all')
        }
        setSelectedId(lastCreatedInspectionId)
        const tracked = lastCreatedImageId
          ? jobManagerRef.current?.getJobByImageId(lastCreatedImageId)
          : null
        if (tracked && tracked.status !== JOB_STATUSES.SUCCEEDED) {
          setAnalysisState(createAnalysisState({ loading: false, error: '', data: null, imageId: lastCreatedImageId }))
        } else {
          setAnalysisState(createAnalysisState({ loading: true, imageId: lastCreatedImageId }))
        }
      }
    }
    if (failures.length > 0 && failures.length === outcomes.length) {
      setUploadError(failures[0].error)
    }
    setUploading(false)
  }

  const analysis = effectiveAnalysisState.data?.analysis || null
  const objects = Array.isArray(analysis?.objects) ? analysis.objects : []
  const selectedProfileInfo = PROMPT_PROFILE_OPTIONS.find(
    (option) => option.value === promptProfile,
  )

  return (
    <div style={{ display: 'grid', gap: 16 }}>
      <section className="surface surface-pad">
        <div className="surface-head" style={{ marginBottom: uploadOpen ? 16 : 0 }}>
          <div>
            <h2>Upload & analyze site images</h2>
            <p>
              Uploads photographs and queues GroundingDINO detection and SAM 2.1 segmentation, saving an inspection record linked to the selected zone.
            </p>
          </div>
          <Button
            variant={uploadOpen ? 'secondary' : 'primary'}
            size="sm"
            onClick={() => setUploadOpen((prev) => !prev)}
          >
            <IconUpload size={14} />
            {uploadOpen ? 'Hide upload form' : 'Upload images'}
          </Button>
        </div>

        {uploadOpen && (
          <form className="form-stack" onSubmit={handleUpload}>
            <div className="form-grid-2">
              <div className="field">
                <label htmlFor="upload-zone-select">Construction zone (optional)</label>
                <select
                  id="upload-zone-select"
                  value={uploadZoneId}
                  onChange={(event) => setUploadZoneId(event.target.value)}
                  disabled={uploading}
                >
                  <option value="">Unassigned (no zone)</option>
                  {zones.map((zone) => (
                    <option key={zone.id} value={zone.id}>
                      {zone.name}
                    </option>
                  ))}
                </select>
                {zonesError && <span className="field-hint" style={{ color: 'var(--danger)' }}>{zonesError}</span>}
              </div>

              <div className="field">
                <label htmlFor="upload-profile-select">Detection prompt profile</label>
                <select
                  id="upload-profile-select"
                  value={promptProfile}
                  onChange={(event) => setPromptProfile(event.target.value)}
                  disabled={uploading}
                >
                  {PROMPT_PROFILE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
                {selectedProfileInfo && (
                  <span className="field-hint">{selectedProfileInfo.hint}</span>
                )}
              </div>
            </div>

            <div className="field">
              <label htmlFor="upload-notes-input">Inspection notes (optional)</label>
              <textarea
                id="upload-notes-input"
                rows={2}
                placeholder="Context for this site photograph (e.g., camera viewpoint, work area, weather)…"
                value={notes}
                onChange={(event) => setNotes(event.target.value)}
                disabled={uploading}
              />
            </div>

            <label className="dropzone">
              <input
                ref={fileInputRef}
                type="file"
                accept="image/jpeg,image/png,image/webp"
                multiple
                onChange={handleFilePick}
                disabled={uploading}
              />
              <span className="dropzone-icon">
                <IconUpload size={16} />
              </span>
              <strong>
                {files.length > 0
                  ? `${files.length} ${files.length === 1 ? 'image' : 'images'} ready`
                  : 'Select construction site photographs'}
              </strong>
              <span>Up to 10 JPEG, PNG, or WEBP images · 15 MB max each</span>
            </label>

            {files.length > 0 && (
              <div className="selected-queue">
                <div className="selected-queue-head">
                  <span>Upload queue ({files.length})</span>
                  <Button variant="ghost" size="sm" onClick={() => setFiles([])} disabled={uploading}>
                    Clear
                  </Button>
                </div>
                {files.map((queueItem) => (
                  <div className="selected-queue-row" key={queueItem.id}>
                    <span>{queueItem.file.name}</span>
                    <small className="mono">{(queueItem.file.size / 1048576).toFixed(2)} MB</small>
                  </div>
                ))}
              </div>
            )}

            {uploadError && <ErrorState message={uploadError} />}

            <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 10 }}>
              {files.length === 0 ? (
                <Button
                  type="button"
                  variant="primary"
                  disabled={uploading}
                  onClick={() => fileInputRef.current?.click()}
                >
                  <IconUpload size={15} />
                  Select images to upload
                </Button>
              ) : (
                <Button type="submit" variant="primary" disabled={uploading}>
                  {uploading
                    ? 'Uploading & queueing…'
                    : `Upload & queue ${files.length} ${files.length === 1 ? 'image' : 'images'}`}
                </Button>
              )}
              {uploading && (
                <span className="loading-state" style={{ padding: 0 }} role="status">
                  <span className="spinner" aria-hidden="true" />
                  <span>Uploading images & queueing GPU analysis…</span>
                </span>
              )}
            </div>

            {batchResults.length > 0 && (
              <div className="batch-results">
                {batchResults.map((outcome, index) => {
                  const liveJob = outcome.ok
                    ? (jobsSnapshot.byJobId[outcome.data.job_id] || null)
                    : null
                  const presentation = outcome.ok
                    ? getJobPresentation(liveJob || { status: outcome.data.job_status })
                    : null
                  return (
                    <div
                      key={`${outcome.filename}-${index}`}
                      className={`batch-row ${outcome.ok ? '' : 'batch-row-error'}`}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                        <strong>{outcome.filename}</strong>
                        {outcome.ok && (
                          <span style={{ color: 'var(--muted)' }}>
                            {outcome.data.zone_name || 'Unassigned'}
                          </span>
                        )}
                      </div>
                      {outcome.ok ? (
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                          {liveJob?.pollError ? (
                            <span style={{ color: 'var(--danger)' }}>{liveJob.pollError}</span>
                          ) : liveJob?.status === JOB_STATUSES.FAILED && liveJob.error_code ? (
                            <span className="mono" style={{ color: 'var(--danger)' }}>
                              {liveJob.error_code}
                            </span>
                          ) : null}
                          <StatusIndicator tone={presentation.tone} dot={presentation.showSpinner}>
                            {presentation.label}
                          </StatusIndicator>
                        </div>
                      ) : (
                        <span>{outcome.error}</span>
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </form>
        )}
      </section>

      <FilterBar>
        <div className="search-input">
          <IconSearch size={15} />
          <input
            type="search"
            placeholder="Filter inspections by filename, zone, or notes…"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
        </div>
        <select
          className="select-inline"
          aria-label="Filter inspections by zone"
          value={zoneFilter}
          onChange={(event) => setZoneFilter(event.target.value)}
        >
          <option value="all">All records ({records.length})</option>
          <option value="unassigned">
            Unassigned ({records.filter((item) => item.zone_id == null).length})
          </option>
          {legacyCount > 0 && (
            <option value="legacy">Previous uploads ({legacyCount})</option>
          )}
          {zones.map((zone) => (
            <option key={zone.id} value={zone.id}>
              {zone.name} ({records.filter((item) => item.zone_id === zone.id).length})
            </option>
          ))}
        </select>
      </FilterBar>

      {inspectionsLoading ? (
        <LoadingState label="Loading inspection history…" />
      ) : inspectionsError ? (
        <ErrorState message={inspectionsError} onRetry={onRetryInspections} />
      ) : filtered.length === 0 ? (
        <EmptyState
          icon={<IconImage size={20} />}
          title={records.length === 0 ? 'No images or inspections yet' : 'No matching records'}
          description={
            records.length === 0
              ? 'Upload your first site photograph above to generate AI detections, masks, and an inspection record.'
              : 'Try adjusting the zone filter or search text.'
          }
        />
      ) : (
        <div className="inspections-layout">
          <div className="inspection-list" role="listbox" aria-label="Inspection history">
            {filtered.map((item) => {
              const cardJob = jobsSnapshot.byImageId[item.image_id] || null
              const cardJobPresentation = getJobPresentation(cardJob)
              return (
                <button
                  key={item.id}
                  type="button"
                  role="option"
                  aria-selected={selected?.id === item.id}
                  className={`inspection-card ${selected?.id === item.id ? 'selected' : ''}`}
                  onClick={() => {
                    if (item.id === selectedId) {
                      if (!cardJob || cardJob.status === JOB_STATUSES.SUCCEEDED) {
                        loadAnalysis(item.image_id, cardJob?.artifacts?.analysis_url || null)
                      }
                    } else {
                      setSelectedId(item.id)
                      if (!cardJob || cardJob.status === JOB_STATUSES.SUCCEEDED) {
                        setAnalysisState(createAnalysisState({ loading: true, imageId: item.image_id }))
                      } else {
                        setAnalysisState(createAnalysisState({ loading: false, imageId: item.image_id }))
                      }
                    }
                  }}
                >
                  <Thumb
                    projectId={projectId}
                    imageId={item.image_id}
                    alt={item.original_filename}
                  />
                  <div className="inspection-card-copy">
                    <strong>{item.original_filename}</strong>
                    <div className="inspection-card-meta">
                      {item.recordType === 'legacy_image' ? (
                        <StatusIndicator tone="info">Previous upload</StatusIndicator>
                      ) : (
                        <StatusIndicator tone={item.zone_name ? 'accent' : 'neutral'}>
                          {item.zone_name || 'Unassigned'}
                        </StatusIndicator>
                      )}
                      {cardJobPresentation && (
                        <StatusIndicator
                          tone={cardJobPresentation.tone}
                          dot={cardJobPresentation.showSpinner}
                        >
                          {cardJobPresentation.label}
                        </StatusIndicator>
                      )}
                      <span>{new Date(item.inspected_at).toLocaleDateString()}</span>
                    </div>
                    {item.notes && (
                      <div className="inspection-card-note">{item.notes}</div>
                    )}
                  </div>
                </button>
              )
            })}
          </div>

          <div className="surface surface-pad">
            {!selected ? (
              <EmptyState
                compact
                icon={<IconImage size={18} />}
                title="Select an inspection"
                description="Choose an inspection from the list to inspect original imagery, detection boxes, segmentation overlay, and AI observations."
              />
            ) : (
              <div>
                <div className="surface-head">
                  <div>
                    <div className="eyebrow">Inspection details</div>
                    <h3>{selected.original_filename}</h3>
                    <p>
                      {new Date(selected.inspected_at).toLocaleString()} · {(selected.file_size / 1024).toFixed(1)} KB
                    </p>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                    {selectedJobPresentation && (
                      <StatusIndicator
                        tone={selectedJobPresentation.tone}
                        dot={selectedJobPresentation.showSpinner}
                      >
                        {selectedJobPresentation.label}
                      </StatusIndicator>
                    )}
                    <StatusIndicator tone={selected.zone_name ? 'accent' : 'neutral'}>
                      {selected.zone_name || 'Unassigned'}
                    </StatusIndicator>
                    {selected.latitude != null && selected.longitude != null && onShowOnMap && (
                      <Button variant="secondary" size="sm" onClick={() => onShowOnMap(selected)}>
                        <IconPin size={13} />
                        Show on map
                      </Button>
                    )}
                  </div>
                </div>

                <ImageViewer
                  key={selected.id}
                  projectId={projectId}
                  imageId={selected.image_id}
                  filename={selected.original_filename}
                  analysisState={effectiveAnalysisState}
                  jobState={selectedJob}
                  onRetryJobStatus={(jobId) => jobManagerRef.current?.retryPolling(jobId)}
                />

                <div className="detail-meta-grid">
                  <div className="surface surface-pad">
                    <div className="eyebrow">Inspection record</div>
                    <dl className="detail-dl">
                      <div>
                        <dt>Zone</dt>
                        <dd>{selected.zone_name || 'Unassigned'}</dd>
                      </div>
                      <div>
                        <dt>GPS coordinates</dt>
                        <dd className="mono">
                          {selected.latitude != null && selected.longitude != null
                            ? `${selected.latitude.toFixed(6)}, ${selected.longitude.toFixed(6)}`
                            : 'No GPS metadata'}
                        </dd>
                      </div>
                      <div>
                        <dt>Notes</dt>
                        <dd>{selected.notes || 'No notes recorded.'}</dd>
                      </div>
                    </dl>
                  </div>

                  <div className="surface surface-pad">
                    <div className="eyebrow">AI observations</div>
                    {selectedJob &&
                    (selectedJob.status === JOB_STATUSES.QUEUED ||
                      selectedJob.status === JOB_STATUSES.PROCESSING) ? (
                      selectedJob.pollError ? (
                        <ErrorState
                          message={selectedJob.pollError}
                          onRetry={
                            selectedJob.pollErrorRetryable
                              ? () => jobManagerRef.current?.retryPolling(selectedJob.job_id)
                              : undefined
                          }
                        />
                      ) : (
                        <LoadingState label={selectedJobPresentation.detail} />
                      )
                    ) : selectedJob?.status === JOB_STATUSES.FAILED ? (
                      <ErrorState message={selectedJobPresentation.detail} />
                    ) : effectiveAnalysisState.loading ? (
                      <LoadingState label="Loading saved analysis…" />
                    ) : effectiveAnalysisState.error ? (
                      <ErrorState
                        message={effectiveAnalysisState.error}
                        onRetry={() =>
                          loadAnalysis(selected.image_id, selectedJob?.artifacts?.analysis_url || null)
                        }
                      />
                    ) : analysis ? (
                      <>
                        <div className="kpi-mini-row">
                          <div className="kpi-mini">
                            <strong className="tabular">{analysis.detection_count ?? objects.length}</strong>
                            <span>Detections</span>
                          </div>
                          <div className="kpi-mini">
                            <strong className="tabular">{analysis.segmentation_count ?? objects.length}</strong>
                            <span>Segmentations</span>
                          </div>
                          {analysis.image_width != null && analysis.image_height != null && (
                            <div className="kpi-mini">
                              <strong className="tabular">{analysis.image_width} × {analysis.image_height}</strong>
                              <span>Dimensions (px)</span>
                            </div>
                          )}
                        </div>

                        {analysis.prompt_profile && (
                          <div className="prompt-chip">
                            <strong>Profile:</strong> {analysis.prompt_profile}
                            {analysis.prompt ? ` · ${analysis.prompt}` : ''}
                          </div>
                        )}
                        {!analysis.prompt_profile && analysis.prompt && (
                          <div className="prompt-chip">
                            <strong>Prompt:</strong> {analysis.prompt}
                          </div>
                        )}

                        {objects.length > 0 ? (
                          <div className="object-rows">
                            {objects.map((object, idx) => (
                              <div className="object-row" key={`${object.object_id || object.label}-${idx}`}>
                                <strong>{object.label}</strong>
                                <span className="mono">
                                  {object.detection_confidence != null
                                    ? `Det ${(object.detection_confidence * 100).toFixed(1)}%`
                                    : 'Det —'}
                                  {object.segmentation_score != null
                                    ? ` · Seg ${(object.segmentation_score * 100).toFixed(1)}%`
                                    : ''}
                                  {object.mask_area_pixels != null
                                    ? ` · ${object.mask_area_pixels.toLocaleString()} px`
                                    : ''}
                                </span>
                              </div>
                            ))}
                          </div>
                        ) : (
                          <p style={{ fontSize: 12, color: 'var(--muted)' }}>
                            No objects recorded in the saved analysis.
                          </p>
                        )}
                      </>
                    ) : null}
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

export function InspectionsPage({
  user,
  projects,
  selectedProject,
  onSelectProject,
  zones,
  zonesError,
  images,
  inspections,
  inspectionsLoading,
  inspectionsError,
  initialZoneId,
  initialInspectionId,
  onRetryInspections,
  onUploadComplete,
  onShowOnMap,
  onGoToProjects,
}) {
  return (
    <div>
      <PageHeader
        eyebrow="Computer Vision"
        title="AI Inspections"
        description="Upload site photographs, select detection prompt profiles, and review GroundingDINO and SAM 2.1 outputs."
      />

      {!user ? (
        <EmptyState
          title="Sign in to run AI inspections"
          description="Authentication is required to upload imagery and view project inspection history."
          action={
            <a className="btn btn-primary btn-md" href="/api/v1/auth/google/login">
              Sign in with Google
            </a>
          }
        />
      ) : projects.length === 0 ? (
        <EmptyState
          title="Create a project first"
          description="Every inspection belongs to a construction project."
          action={
            <Button variant="primary" onClick={onGoToProjects}>
              Go to Projects
            </Button>
          }
        />
      ) : !selectedProject ? (
        <EmptyState
          title="Select a project"
          description="Choose a project from the dropdown to inspect or upload photographs."
          action={
            <select
              className="select-inline"
              defaultValue=""
              onChange={(event) => event.target.value && onSelectProject(event.target.value)}
            >
              <option value="">Choose a project…</option>
              {projects.map((project) => (
                <option key={project.id} value={project.id}>
                  {project.project_name}
                </option>
              ))}
            </select>
          }
        />
      ) : (
        <InspectionsWorkspace
          key={`${selectedProject.id}-${initialZoneId || 'all'}-${initialInspectionId || 'none'}`}
          projectId={selectedProject.id}
          zones={zones}
          zonesError={zonesError}
          images={images}
          inspections={inspections}
          inspectionsLoading={inspectionsLoading}
          inspectionsError={inspectionsError}
          initialZoneId={initialZoneId}
          initialInspectionId={initialInspectionId}
          showUploadDefault
          onRetryInspections={onRetryInspections}
          onUploadComplete={onUploadComplete}
          onShowOnMap={onShowOnMap}
        />
      )}
    </div>
  )
}
