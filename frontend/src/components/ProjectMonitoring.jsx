import { useState } from 'react'

function InspectionThumbnail({ src, alt }) {
  const [failed, setFailed] = useState(false)

  if (failed) {
    return (
      <div className="inspection-thumb inspection-thumb-fallback" aria-label={alt}>
        ▧
      </div>
    )
  }

  return (
    <img
      className="inspection-thumb"
      src={src}
      alt={alt}
      loading="lazy"
      onError={() => setFailed(true)}
    />
  )
}

function AuthorizedImage({ src, alt, unavailableLabel }) {
  const [status, setStatus] = useState('loading')

  if (status === 'error') {
    return <div className="inspection-image-missing">{unavailableLabel}</div>
  }

  return (
    <div className="authorized-image-frame">
      {status === 'loading' && (
        <div className="inspection-image-loading">Loading image…</div>
      )}
      <img
        src={src}
        alt={alt}
        className={status === 'loading' ? 'image-hidden' : ''}
        onLoad={() => setStatus('loaded')}
        onError={() => setStatus('error')}
      />
    </div>
  )
}

export function ZonesPanel({
  zones,
  loading,
  error,
  onRetry,
  onCreateZone,
  onFilterInspections,
  onUploadToZone,
}) {
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [formError, setFormError] = useState('')
  const [formMessage, setFormMessage] = useState('')

  async function handleSubmit(event) {
    event.preventDefault()
    setFormError('')
    setFormMessage('')

    const trimmedName = name.trim()
    if (!trimmedName) {
      setFormError('Zone name is required.')
      return
    }

    setSubmitting(true)
    try {
      const created = await onCreateZone({
        name: trimmedName,
        description: description.trim() || null,
      })
      setName('')
      setDescription('')
      setFormMessage(`Zone "${created.name}" created.`)
    } catch (err) {
      setFormError(err.message || 'Could not create construction zone.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="project-images-panel zones-panel">
      <div className="projects-list-heading">
        <div>
          <h3>Construction zones</h3>
          <p>Organize inspections by physical site area. Zone creation requires owner or admin access.</p>
        </div>
        <span>{zones.length} {zones.length === 1 ? 'ZONE' : 'ZONES'}</span>
      </div>

      <form className="zone-create-form" onSubmit={handleSubmit}>
        <div className="zone-create-grid">
          <input
            type="text"
            maxLength={255}
            placeholder="Zone name (e.g., Zone A - Foundation)"
            value={name}
            onChange={(event) => setName(event.target.value)}
            disabled={submitting}
            required
          />
          <input
            type="text"
            placeholder="Optional description"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            disabled={submitting}
          />
          <button className="primary-button" type="submit" disabled={submitting}>
            {submitting ? 'Creating...' : '+ Add zone'}
          </button>
        </div>
        {formError && <div className="inline-alert inline-alert-error">{formError}</div>}
        {formMessage && <div className="inline-alert inline-alert-success">{formMessage}</div>}
      </form>

      {loading && <p className="panel-state-note">Loading construction zones…</p>}

      {!loading && error && (
        <div className="inline-alert inline-alert-error">
          <span>{error}</span>
          <button type="button" className="text-button inline-retry" onClick={onRetry}>Retry</button>
        </div>
      )}

      {!loading && !error && zones.length === 0 && (
        <div className="projects-empty compact-empty">
          <span>⌖</span>
          <h3>No construction zones yet</h3>
          <p>Create zones above to link uploaded site inspections to specific areas.</p>
        </div>
      )}

      {!loading && !error && zones.length > 0 && (
        <div className="zone-list">
          {zones.map((zone) => (
            <article className="zone-row" key={zone.id}>
              <div className="zone-row-info">
                <strong>{zone.name}</strong>
                <p>{zone.description || 'No description added'}</p>
                <small>Created {new Date(zone.created_at).toLocaleString()}</small>
              </div>
              <div className="zone-row-actions">
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => onFilterInspections(zone.id)}
                >
                  View inspections
                </button>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => onUploadToZone(zone.id)}
                >
                  Upload here
                </button>
              </div>
            </article>
          ))}
        </div>
      )}
    </div>
  )
}

function InspectionDetail({
  projectId,
  inspection,
  analysisState,
  onRetryAnalysis,
}) {
  const [viewMode, setViewMode] = useState('original')
  const analysis = analysisState.data?.analysis || null
  const objects = Array.isArray(analysis?.objects) ? analysis.objects : []
  const hasGps = inspection.latitude != null && inspection.longitude != null

  const viewOptions = [
    { id: 'original', label: 'Original' },
    { id: 'annotated', label: 'Detection boxes' },
    { id: 'overlay', label: 'Segmentation overlay' },
  ]

  function renderSelectedImage() {
    if (viewMode === 'original') {
      return (
        <AuthorizedImage
          key={`orig-${inspection.image_id}`}
          src={`/api/v1/projects/${projectId}/images/${inspection.image_id}/file`}
          alt={`Original ${inspection.original_filename}`}
          unavailableLabel="Original image file is unavailable."
        />
      )
    }

    if (analysisState.loading) {
      return <div className="inspection-image-missing">Checking saved analysis…</div>
    }

    if (analysisState.error) {
      return <div className="inspection-image-missing">{analysisState.error}</div>
    }

    if (viewMode === 'annotated') {
      if (analysis?.has_annotated_image) {
        return (
          <AuthorizedImage
            key={`ann-${inspection.image_id}`}
            src={`/api/v1/projects/${projectId}/images/${inspection.image_id}/annotated`}
            alt={`Detection boxes for ${inspection.original_filename}`}
            unavailableLabel="Detection boxes image could not be loaded."
          />
        )
      }
      return (
        <div className="inspection-image-missing">
          No detection boxes image is available for this inspection.
        </div>
      )
    }

    if (analysis?.has_segmented_overlay) {
      return (
        <AuthorizedImage
          key={`ovl-${inspection.image_id}`}
          src={`/api/v1/projects/${projectId}/images/${inspection.image_id}/overlay`}
          alt={`Segmentation overlay for ${inspection.original_filename}`}
          unavailableLabel="Segmentation overlay could not be loaded."
        />
      )
    }

    return (
      <div className="inspection-image-missing">
        No segmentation overlay is available for this inspection.
      </div>
    )
  }

  return (
    <div className="inspection-detail">
      <div className="inspection-detail-header">
        <div>
          <span className="eyebrow">INSPECTION DETAILS</span>
          <h3>{inspection.original_filename}</h3>
          <p className="inspection-detail-subtitle">
            Inspected {new Date(inspection.inspected_at).toLocaleString()} · {(inspection.file_size / 1024).toFixed(1)} KB
          </p>
        </div>
        <span className={`zone-badge ${inspection.zone_name ? '' : 'zone-badge-unassigned'}`}>
          {inspection.zone_name || 'Unassigned'}
        </span>
      </div>

      <div className="inspection-viewer-card">
        <div className="inspection-viewer-toolbar">
          <div className="view-mode-selector" role="tablist" aria-label="Inspection image view">
            {viewOptions.map((option) => (
              <button
                key={option.id}
                type="button"
                role="tab"
                aria-selected={viewMode === option.id}
                className={`view-mode-button ${viewMode === option.id ? 'active' : ''}`}
                onClick={() => setViewMode(option.id)}
              >
                {option.label}
              </button>
            ))}
          </div>
          <span className="viewer-mode-caption">
            {viewMode === 'original' && 'Original uploaded image'}
            {viewMode === 'annotated' && 'GroundingDINO detection boxes'}
            {viewMode === 'overlay' && 'SAM 2.1 segmentation overlay'}
          </span>
        </div>

        <div className="inspection-media-card inspection-media-single">
          {renderSelectedImage()}
        </div>
      </div>

      <div className="inspection-meta-grid">
        <div className="analysis-summary">
          <span className="eyebrow">INSPECTION RECORD</span>
          <dl className="inspection-meta-list">
            <div>
              <dt>Zone</dt>
              <dd>{inspection.zone_name || 'Unassigned'}</dd>
            </div>
            <div>
              <dt>GPS coordinates</dt>
              <dd>
                {hasGps
                  ? `${inspection.latitude.toFixed(6)}, ${inspection.longitude.toFixed(6)}`
                  : 'No GPS metadata'}
              </dd>
            </div>
            <div>
              <dt>Notes</dt>
              <dd>{inspection.notes || 'No notes recorded.'}</dd>
            </div>
          </dl>
        </div>

        <div className="analysis-summary">
          <span className="eyebrow">AI OBSERVATIONS</span>
          {analysisState.loading && (
            <p className="panel-state-note">Loading saved AI results…</p>
          )}
          {!analysisState.loading && analysisState.error && (
            <div className="inline-alert inline-alert-error">
              <span>{analysisState.error}</span>
              <button type="button" className="text-button inline-retry" onClick={onRetryAnalysis}>Retry</button>
            </div>
          )}
          {!analysisState.loading && !analysisState.error && analysis && (
            <>
              <div className="analysis-kpi-row">
                <div>
                  <strong>{analysis.detection_count ?? objects.length}</strong>
                  <span>Detections</span>
                </div>
                <div>
                  <strong>{analysis.segmentation_count ?? objects.length}</strong>
                  <span>Segmentations</span>
                </div>
                {analysis.image_width != null && analysis.image_height != null && (
                  <div>
                    <strong>{analysis.image_width} × {analysis.image_height}</strong>
                    <span>Dimensions (px)</span>
                  </div>
                )}
              </div>

              {analysis.prompt && (
                <p className="analysis-prompt">
                  <strong>Prompt:</strong> {analysis.prompt}
                </p>
              )}

              {objects.length > 0 ? (
                <div className="analysis-object-list">
                  {objects.map((object, index) => (
                    <div key={`${object.object_id || object.label}-${index}`}>
                      <strong>{object.label}</strong>
                      <span>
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
                <p className="panel-state-note">No objects recorded in the saved analysis.</p>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}

export function InspectionsPanel({
  projectId,
  inspections,
  inspectionsLoading,
  inspectionsError,
  zones,
  zoneFilter,
  onZoneFilterChange,
  onRetryInspections,
  onUpload,
  selectedInspectionId,
  onSelectInspection,
  analysisState,
  onRetryAnalysis,
}) {
  const filteredInspections = inspections.filter((inspection) => {
    if (zoneFilter === 'all') return true
    if (zoneFilter === 'unassigned') return inspection.zone_id == null
    return inspection.zone_id === zoneFilter
  })

  const selectedInspection = filteredInspections.find(
    (item) => item.id === selectedInspectionId,
  ) || null

  return (
    <div className="project-images-panel">
      <div className="projects-list-heading">
        <div>
          <h3>Inspection history</h3>
          <p>Review site inspections, assigned zones, original and annotated imagery, and saved AI results.</p>
        </div>
        <button className="primary-button" onClick={onUpload}>+ New inspection upload</button>
      </div>

      <div className="inspection-filter-bar">
        <label className="project-select-label compact-select">
          Filter by zone
          <select
            value={zoneFilter}
            onChange={(event) => onZoneFilterChange(event.target.value)}
          >
            <option value="all">All zones ({inspections.length})</option>
            <option value="unassigned">
              Unassigned ({inspections.filter((item) => item.zone_id == null).length})
            </option>
            {zones.map((zone) => (
              <option key={zone.id} value={zone.id}>
                {zone.name} ({inspections.filter((item) => item.zone_id === zone.id).length})
              </option>
            ))}
          </select>
        </label>
      </div>

      {inspectionsLoading && <p className="panel-state-note">Loading inspection history…</p>}

      {!inspectionsLoading && inspectionsError && (
        <div className="inline-alert inline-alert-error">
          <span>{inspectionsError}</span>
          <button type="button" className="text-button inline-retry" onClick={onRetryInspections}>Retry</button>
        </div>
      )}

      {!inspectionsLoading && !inspectionsError && filteredInspections.length === 0 && (
        <div className="projects-empty compact-empty">
          <span>▣</span>
          <h3>{inspections.length === 0 ? 'No inspections recorded yet' : 'No inspections match this zone filter'}</h3>
          <p>
            {inspections.length === 0
              ? 'Upload a construction site image to create the first inspection record.'
              : 'Choose another zone filter or upload a new site image for this zone.'}
          </p>
          <button className="primary-button" onClick={onUpload}>Upload site image</button>
        </div>
      )}

      {!inspectionsLoading && !inspectionsError && filteredInspections.length > 0 && (
        <div className="project-image-list">
          {filteredInspections.map((inspection) => {
            const hasGps = inspection.latitude != null && inspection.longitude != null
            return (
              <article
                className={`project-image-row inspection-row ${selectedInspection?.id === inspection.id ? 'chosen' : ''}`}
                key={inspection.id}
                onClick={() => onSelectInspection(inspection)}
              >
                <InspectionThumbnail
                  key={`thumb-${inspection.image_id}`}
                  src={`/api/v1/projects/${projectId}/images/${inspection.image_id}/file`}
                  alt={inspection.original_filename}
                />
                <div className="inspection-row-main">
                  <div className="inspection-row-title">
                    <strong>{inspection.original_filename}</strong>
                    <span className={`zone-badge ${inspection.zone_name ? '' : 'zone-badge-unassigned'}`}>
                      {inspection.zone_name || 'Unassigned'}
                    </span>
                  </div>
                  <p>
                    {new Date(inspection.inspected_at).toLocaleString()}
                    {hasGps
                      ? ` · GPS ${inspection.latitude.toFixed(5)}, ${inspection.longitude.toFixed(5)}`
                      : ' · no GPS metadata'}
                  </p>
                  {inspection.notes && <p className="inspection-note-preview">{inspection.notes}</p>}
                </div>
                <span className="inspection-row-size">{(inspection.file_size / 1024).toFixed(1)} KB</span>
              </article>
            )
          })}
        </div>
      )}

      {selectedInspection && (
        <InspectionDetail
          key={selectedInspection.id}
          projectId={projectId}
          inspection={selectedInspection}
          analysisState={analysisState}
          onRetryAnalysis={onRetryAnalysis}
        />
      )}
    </div>
  )
}
