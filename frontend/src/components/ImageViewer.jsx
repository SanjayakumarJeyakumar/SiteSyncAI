import { useState } from 'react'
import { getJobPresentation, JOB_STATUSES, resolveViewerAssetUrls } from '../lib/inferenceJobs.js'
import { IconImage, IconMaximize } from './Icons.jsx'
import { Button, Modal } from './ui.jsx'

const VIEW_MODES = [
  { id: 'original', label: 'Original', caption: 'Uploaded site photograph' },
  { id: 'annotated', label: 'Detection boxes', caption: 'GroundingDINO bounding boxes' },
  { id: 'overlay', label: 'Segmentation overlay', caption: 'SAM 2.1 mask overlay' },
]

function AuthorizedFrame({ src, alt, unavailableLabel, expanded = false }) {
  const [status, setStatus] = useState('loading')

  if (status === 'error') {
    return (
      <div className="viewer-empty">
        <IconImage size={20} />
        <span>{unavailableLabel}</span>
      </div>
    )
  }

  return (
    <div className={`viewer-frame ${expanded ? 'viewer-frame-expanded' : ''}`}>
      {status === 'loading' && (
        <div className="viewer-loading" role="status">
          <span className="spinner" aria-hidden="true" />
          <span>Loading image…</span>
        </div>
      )}
      <img
        src={src}
        alt={alt}
        className={status === 'loading' ? 'viewer-img-hidden' : ''}
        onLoad={() => setStatus('loaded')}
        onError={() => setStatus('error')}
      />
    </div>
  )
}

export function ImageViewer({
  projectId,
  imageId,
  filename,
  analysisState,
  jobState = null,
  onRetryJobStatus = null,
}) {
  const [viewMode, setViewMode] = useState('original')
  const [expanded, setExpanded] = useState(false)

  const analysis = analysisState?.data?.analysis || null
  const activeOption = VIEW_MODES.find((mode) => mode.id === viewMode) || VIEW_MODES[0]
  const jobPresentation = getJobPresentation(jobState)
  const assetUrls = resolveViewerAssetUrls({
    projectId,
    imageId,
    analysis,
    jobEntry: jobState,
  })

  const jobInProgress =
    jobState?.status === JOB_STATUSES.QUEUED ||
    jobState?.status === JOB_STATUSES.PROCESSING
  const jobFailed = jobState?.status === JOB_STATUSES.FAILED

  const activeSrc =
    viewMode === 'annotated'
      ? assetUrls.annotatedUrl
      : viewMode === 'overlay'
        ? assetUrls.overlayUrl
        : assetUrls.originalUrl

  const canShowImage =
    viewMode === 'original' ||
    (!jobInProgress && !jobFailed && Boolean(activeSrc) &&
      (jobState?.status === JOB_STATUSES.SUCCEEDED ||
        (!analysisState?.loading && !analysisState?.error)))

  const activeAlt = `${activeOption.label} — ${filename}`

  function renderViewerBody(isExpanded = false) {
    if (viewMode !== 'original' && jobInProgress) {
      if (jobState?.pollError) {
        return (
          <div className="viewer-empty">
            <IconImage size={20} />
            <span>{jobState.pollError}</span>
            {jobState.pollErrorRetryable && onRetryJobStatus && (
              <Button variant="secondary" size="sm" onClick={() => onRetryJobStatus(jobState.job_id)}>
                Retry status check
              </Button>
            )}
          </div>
        )
      }
      return (
        <div className="viewer-empty">
          <span className="spinner" aria-hidden="true" />
          <span>{jobPresentation?.detail || 'Processing AI analysis…'}</span>
        </div>
      )
    }

    if (viewMode !== 'original' && jobFailed) {
      return (
        <div className="viewer-empty">
          <IconImage size={20} />
          <span>{jobPresentation?.detail || 'Analysis failed.'}</span>
        </div>
      )
    }

    if (viewMode !== 'original' && !jobState && analysisState?.loading) {
      return (
        <div className="viewer-empty">
          <span className="spinner" aria-hidden="true" />
          <span>Checking saved analysis…</span>
        </div>
      )
    }

    if (viewMode !== 'original' && !jobState && analysisState?.error) {
      return (
        <div className="viewer-empty">
          <IconImage size={20} />
          <span>{analysisState.error}</span>
        </div>
      )
    }

    if (!canShowImage) {
      return (
        <div className="viewer-empty">
          <IconImage size={20} />
          <span>
            {viewMode === 'annotated'
              ? 'No detection boxes image is available for this inspection.'
              : 'No segmentation overlay is available for this inspection.'}
          </span>
        </div>
      )
    }

    return (
      <AuthorizedFrame
        key={`${viewMode}-${imageId}-${activeSrc}-${isExpanded ? 'exp' : 'inline'}`}
        src={activeSrc}
        alt={activeAlt}
        expanded={isExpanded}
        unavailableLabel={`${activeOption.label} could not be loaded.`}
      />
    )
  }

  return (
    <div className="image-viewer">
      <div className="image-viewer-bar">
        <div className="segmented-control" role="tablist" aria-label="Inspection image layer">
          {VIEW_MODES.map((mode) => (
            <button
              key={mode.id}
              type="button"
              role="tab"
              aria-selected={viewMode === mode.id}
              className={`segmented-btn ${viewMode === mode.id ? 'active' : ''}`}
              onClick={() => setViewMode(mode.id)}
            >
              {mode.label}
            </button>
          ))}
        </div>

        <div className="image-viewer-meta">
          <span>{activeOption.caption}</span>
          {canShowImage && (
            <button
              type="button"
              className="icon-button"
              aria-label="Expand image"
              title="Expand view"
              onClick={() => setExpanded(true)}
            >
              <IconMaximize size={15} />
            </button>
          )}
        </div>
      </div>

      <div className="image-viewer-stage">{renderViewerBody(false)}</div>

      {expanded && (
        <Modal
          title={`${activeOption.label} — ${filename}`}
          subtitle={activeOption.caption}
          onClose={() => setExpanded(false)}
          maxWidth={980}
        >
          {renderViewerBody(true)}
        </Modal>
      )}
    </div>
  )
}
