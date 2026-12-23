import {
  InvalidJobResponseError,
  isAbortError,
  isRetryableJobPollError,
  projectImageUrl,
} from './api.js'
import {
  loadStoredJobsForProject,
  removeStoredJob,
  upsertStoredJob,
} from './jobStorage.js'

export const DEFAULT_JOB_POLL_INTERVAL_MS = 2000
export const DEFAULT_MAX_TRANSIENT_POLL_ERRORS = 4

export const JOB_STATUSES = Object.freeze({
  QUEUED: 'queued',
  PROCESSING: 'processing',
  SUCCEEDED: 'succeeded',
  FAILED: 'failed',
})

const VALID_JOB_STATUSES = new Set(Object.values(JOB_STATUSES))
const TERMINAL_JOB_STATUSES = new Set([JOB_STATUSES.SUCCEEDED, JOB_STATUSES.FAILED])
const REPLAY_STATUS_RANK = Object.freeze({
  [JOB_STATUSES.QUEUED]: 1,
  [JOB_STATUSES.PROCESSING]: 2,
  [JOB_STATUSES.SUCCEEDED]: 3,
  [JOB_STATUSES.FAILED]: 3,
})

export function isValidJobStatus(status) {
  return typeof status === 'string' && VALID_JOB_STATUSES.has(status)
}

export function isTerminalJobStatus(status) {
  return typeof status === 'string' && TERMINAL_JOB_STATUSES.has(status)
}

/**
 * Prevent idempotent upload replays (`queued`) from regressing a job already known
 * locally to be `processing` or terminal (`succeeded`/`failed`).
 */
export function resolveReplaySafeJobStatus(existingStatus, incomingStatus) {
  if (!isValidJobStatus(existingStatus)) {
    return incomingStatus
  }
  if (isTerminalJobStatus(existingStatus)) {
    return existingStatus
  }
  const existingRank = REPLAY_STATUS_RANK[existingStatus] || 0
  const incomingRank = REPLAY_STATUS_RANK[incomingStatus] || 0
  return incomingRank < existingRank ? existingStatus : incomingStatus
}

export function isSafeApiRelativeUrl(value) {
  return typeof value === 'string' && value.startsWith('/api/')
}

export function generateIdempotencyKey() {
  const cryptoObj = typeof globalThis !== 'undefined' ? globalThis.crypto : null
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
    return cryptoObj.randomUUID()
  }
  if (cryptoObj && typeof cryptoObj.getRandomValues === 'function') {
    const bytes = new Uint8Array(16)
    cryptoObj.getRandomValues(bytes)
    bytes[6] = (bytes[6] & 0x0f) | 0x40
    bytes[8] = (bytes[8] & 0x3f) | 0x80
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
  }
  return `upload-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`
}

export function createUploadQueueItems(fileList, makeKey = generateIdempotencyKey) {
  const files = Array.from(fileList || []).slice(0, 10)
  return files.map((file, idx) => ({
    id: `${file.name}-${file.size}-${file.lastModified || idx}-${idx}`,
    file,
    idempotencyKey: makeKey(),
  }))
}

/**
 * Retain failed items (with their original idempotencyKey intact for safe retries)
 * while removing items whose HTTP 202 acceptance already succeeded.
 */
export function reconcileUploadQueueAfterBatch(queueItems, outcomes) {
  if (!Array.isArray(queueItems) || queueItems.length === 0) {
    return []
  }
  const acceptedKeys = new Set(
    (outcomes || [])
      .filter((item) => item && item.ok && item.queueItemId)
      .map((item) => item.queueItemId),
  )
  return queueItems.filter((item) => !acceptedKeys.has(item.id))
}

export function shouldResetZoneFilterForUpload({ zoneFilter, uploadedZoneId }) {
  if (!zoneFilter || zoneFilter === 'all') {
    return false
  }
  if (zoneFilter === 'legacy') {
    return true
  }
  if (zoneFilter === 'unassigned') {
    return Boolean(uploadedZoneId)
  }
  return (uploadedZoneId || null) !== zoneFilter
}

export function normalizeJobArtifacts(artifacts) {
  if (artifacts === null || artifacts === undefined) {
    return null
  }
  if (typeof artifacts !== 'object' || Array.isArray(artifacts)) {
    throw new InvalidJobResponseError('Job status response contained invalid artifacts metadata.')
  }
  return {
    original_url: isSafeApiRelativeUrl(artifacts.original_url) ? artifacts.original_url : null,
    annotated_url: isSafeApiRelativeUrl(artifacts.annotated_url) ? artifacts.annotated_url : null,
    overlay_url: isSafeApiRelativeUrl(artifacts.overlay_url) ? artifacts.overlay_url : null,
    analysis_url: isSafeApiRelativeUrl(artifacts.analysis_url) ? artifacts.analysis_url : null,
  }
}

export function normalizeUploadAcceptedResponse(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new InvalidJobResponseError('Invalid upload response received from server.')
  }
  const jobId = typeof payload.job_id === 'string' || typeof payload.job_id === 'number'
    ? String(payload.job_id).trim()
    : ''
  const imageId = typeof payload.image_id === 'string' || typeof payload.image_id === 'number'
    ? String(payload.image_id).trim()
    : ''
  const projectId = typeof payload.project_id === 'string' || typeof payload.project_id === 'number'
    ? String(payload.project_id).trim()
    : ''

  if (!jobId || !imageId || !projectId) {
    throw new InvalidJobResponseError('Upload response is missing required job tracking identifiers.')
  }
  if (!isValidJobStatus(payload.job_status)) {
    throw new InvalidJobResponseError('Upload response returned an unrecognized job status.')
  }

  return {
    status: payload.status || 'accepted',
    project_id: projectId,
    image_id: imageId,
    inspection_id: payload.inspection_id ? String(payload.inspection_id) : null,
    job_id: jobId,
    job_status: payload.job_status,
    processing_version: payload.processing_version || null,
    prompt_profile: payload.prompt_profile || null,
    saved_filename: payload.saved_filename || null,
    original_filename: payload.original_filename || '',
    uploaded_at: payload.uploaded_at || null,
    zone_id: payload.zone_id ?? null,
    zone_name: payload.zone_name ?? null,
    notes: payload.notes ?? null,
    image_dimensions: payload.image_dimensions || null,
    idempotent_replay: Boolean(payload.idempotent_replay),
  }
}

export function normalizeJobStatusResponse(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new InvalidJobResponseError('Invalid inference job status response.')
  }
  const jobId = typeof payload.job_id === 'string' || typeof payload.job_id === 'number'
    ? String(payload.job_id).trim()
    : ''
  const imageId = typeof payload.image_id === 'string' || typeof payload.image_id === 'number'
    ? String(payload.image_id).trim()
    : ''
  const projectId = typeof payload.project_id === 'string' || typeof payload.project_id === 'number'
    ? String(payload.project_id).trim()
    : ''

  if (!jobId || !imageId || !projectId) {
    throw new InvalidJobResponseError('Job status response is missing required identifiers.')
  }
  if (!isValidJobStatus(payload.status)) {
    throw new InvalidJobResponseError('Job status response returned an unrecognized status.')
  }

  const artifacts =
    payload.status === JOB_STATUSES.SUCCEEDED
      ? normalizeJobArtifacts(payload.artifacts)
      : null

  return {
    project_id: projectId,
    job_id: jobId,
    image_id: imageId,
    status: payload.status,
    prompt_profile: payload.prompt_profile || null,
    processing_version: payload.processing_version || null,
    attempts: typeof payload.attempts === 'number' ? payload.attempts : 0,
    max_attempts: typeof payload.max_attempts === 'number' ? payload.max_attempts : 0,
    created_at: payload.created_at || null,
    started_at: payload.started_at || null,
    completed_at: payload.completed_at || null,
    error_code: typeof payload.error_code === 'string' && payload.error_code.trim()
      ? payload.error_code.trim()
      : null,
    artifacts,
  }
}

export function buildJobsSnapshot(projectId, list) {
  const safeList = Array.isArray(list) ? list.map((entry) => ({ ...entry })) : []
  const byImageId = {}
  const byJobId = {}
  for (const entry of safeList) {
    byImageId[entry.image_id] = entry
    byJobId[entry.job_id] = entry
  }
  return {
    projectId: projectId ? String(projectId) : null,
    jobs: safeList,
    byImageId,
    byJobId,
  }
}

export function getJobPresentation(job) {
  if (!job) {
    return null
  }
  const status = job.status
  if (status !== JOB_STATUSES.SUCCEEDED && status !== JOB_STATUSES.FAILED && job.pollError && !job.isPolling) {
    return {
      label: job.pollErrorRetryable ? 'Status paused' : 'Status error',
      tone: 'danger',
      detail: job.pollError,
      showSpinner: false,
    }
  }
  if (status === JOB_STATUSES.QUEUED) {
    const retrying = Boolean(job.error_code && job.attempts > 0)
    return {
      label: retrying ? 'Re-queued' : 'Queued',
      tone: 'warn',
      detail: retrying
        ? `Waiting for GPU worker retry (${job.attempts}/${job.max_attempts || '?'}).`
        : 'Queued for GPU worker…',
      showSpinner: true,
    }
  }
  if (status === JOB_STATUSES.PROCESSING) {
    return {
      label: 'Processing',
      tone: 'info',
      detail: 'Running GroundingDINO detection and SAM 2.1 segmentation…',
      showSpinner: true,
    }
  }
  if (status === JOB_STATUSES.SUCCEEDED) {
    return {
      label: 'Completed',
      tone: 'accent',
      detail: 'AI detection and segmentation artifacts are ready.',
      showSpinner: false,
    }
  }
  if (status === JOB_STATUSES.FAILED) {
    return {
      label: 'Failed',
      tone: 'danger',
      detail: job.error_code
        ? `Analysis failed (${job.error_code}).`
        : 'Analysis failed.',
      showSpinner: false,
    }
  }
  return {
    label: String(status || 'Unknown'),
    tone: 'neutral',
    detail: '',
    showSpinner: false,
  }
}

export function resolveViewerAssetUrls({ projectId, imageId, analysis, jobEntry }) {
  const defaultOriginal = projectImageUrl(projectId, imageId, 'original')
  if (!projectId || !imageId) {
    return {
      originalUrl: defaultOriginal,
      annotatedUrl: null,
      overlayUrl: null,
      analysisUrl: null,
    }
  }

  const artifacts =
    jobEntry?.status === JOB_STATUSES.SUCCEEDED ? jobEntry.artifacts : null

  if (artifacts) {
    return {
      originalUrl: artifacts.original_url || defaultOriginal,
      annotatedUrl: artifacts.annotated_url || null,
      overlayUrl: artifacts.overlay_url || null,
      analysisUrl: artifacts.analysis_url || null,
    }
  }

  if (jobEntry && jobEntry.status !== JOB_STATUSES.SUCCEEDED) {
    return {
      originalUrl: defaultOriginal,
      annotatedUrl: null,
      overlayUrl: null,
      analysisUrl: null,
    }
  }

  return {
    originalUrl: defaultOriginal,
    annotatedUrl: analysis?.has_annotated_image
      ? projectImageUrl(projectId, imageId, 'annotated')
      : null,
    overlayUrl: analysis?.has_segmented_overlay
      ? projectImageUrl(projectId, imageId, 'overlay')
      : null,
    analysisUrl: null,
  }
}

/**
 * Manages asynchronous inference jobs for the currently active project,
 * with same-browser sessionStorage persistence across tab switches, project
 * switches, and browser refreshes.
 */
export function createInferenceJobManager({
  fetchJobStatus,
  pollIntervalMs = DEFAULT_JOB_POLL_INTERVAL_MS,
  initialPollDelayMs,
  maxTransientErrors = DEFAULT_MAX_TRANSIENT_POLL_ERRORS,
  persist = true,
  storage,
  onJobsChange,
  onJobSucceeded,
  onJobFailed,
  scheduleTimeout = (...args) => globalThis.setTimeout(...args),
  cancelTimeout = (...args) => globalThis.clearTimeout(...args),
} = {}) {
  let activeProjectId = null
  let generation = 0
  let disposed = false

  const jobsById = new Map()
  const jobIdByImageId = new Map()
  const timersByJobId = new Map()
  const controllersByJobId = new Map()
  const inFlightByJobId = new Set()

  const firstPollDelay =
    typeof initialPollDelayMs === 'number'
      ? Math.max(0, initialPollDelayMs)
      : Math.min(750, pollIntervalMs)

  function syncJobToStorage(job) {
    if (!persist || !job) return
    upsertStoredJob(job, storage)
  }

  function deleteJobFromStorage(projectId, jobId) {
    if (!persist) return
    removeStoredJob(projectId, jobId, storage)
  }

  function emitSnapshot() {
    if (!onJobsChange || disposed) return
    onJobsChange(buildJobsSnapshot(activeProjectId, Array.from(jobsById.values())))
  }

  function clearJobRuntime(jobId) {
    const timer = timersByJobId.get(jobId)
    if (timer !== undefined) {
      cancelTimeout(timer)
      timersByJobId.delete(jobId)
    }
    const controller = controllersByJobId.get(jobId)
    if (controller) {
      controllersByJobId.delete(jobId)
      controller.abort()
    }
    inFlightByJobId.delete(jobId)
  }

  function resetAllRuntime() {
    for (const timer of timersByJobId.values()) {
      cancelTimeout(timer)
    }
    timersByJobId.clear()

    for (const controller of controllersByJobId.values()) {
      controller.abort()
    }
    controllersByJobId.clear()
    inFlightByJobId.clear()
    jobsById.clear()
    jobIdByImageId.clear()
  }

  function isCurrent(expectedGeneration, expectedProjectId) {
    return (
      !disposed &&
      expectedGeneration === generation &&
      expectedProjectId != null &&
      expectedProjectId === activeProjectId
    )
  }

  function scheduleNextPoll(jobId, expectedGeneration, expectedProjectId, delayMs) {
    if (!isCurrent(expectedGeneration, expectedProjectId)) return
    const job = jobsById.get(jobId)
    if (!job || (isTerminalJobStatus(job.status) && !job._needsCompletionSync)) return
    if (inFlightByJobId.has(jobId) || timersByJobId.has(jobId)) return

    const timerId = scheduleTimeout(() => {
      timersByJobId.delete(jobId)
      void pollOnce(jobId, expectedGeneration, expectedProjectId)
    }, Math.max(0, delayMs))
    timersByJobId.set(jobId, timerId)
  }

  async function finalizeSucceededJob(updated, expectedGeneration, expectedProjectId) {
    if (!onJobSucceeded) {
      deleteJobFromStorage(updated.project_id, updated.job_id)
      return
    }
    try {
      await onJobSucceeded({ ...updated })
      deleteJobFromStorage(updated.project_id, updated.job_id)
    } catch {
      // Keep stored entry if frontend inspection/analysis refresh failed so retry/reload can recover.
      if (isCurrent(expectedGeneration, expectedProjectId)) {
        const current = jobsById.get(updated.job_id)
        if (current) {
          syncJobToStorage(current)
        }
      }
    }
  }

  async function pollOnce(jobId, expectedGeneration, expectedProjectId) {
    if (!isCurrent(expectedGeneration, expectedProjectId)) return
    const existing = jobsById.get(jobId)
    if (!existing || (isTerminalJobStatus(existing.status) && !existing._needsCompletionSync)) {
      return
    }
    if (inFlightByJobId.has(jobId)) return

    const existingTimer = timersByJobId.get(jobId)
    if (existingTimer !== undefined) {
      cancelTimeout(existingTimer)
      timersByJobId.delete(jobId)
    }

    const controller = new AbortController()
    inFlightByJobId.add(jobId)
    controllersByJobId.set(jobId, controller)
    jobsById.set(jobId, { ...existing, isPolling: true })
    emitSnapshot()

    try {
      const raw = await fetchJobStatus(expectedProjectId, jobId, {
        signal: controller.signal,
      })

      if (!isCurrent(expectedGeneration, expectedProjectId)) return
      const current = jobsById.get(jobId)
      if (!current) return

      const normalized = normalizeJobStatusResponse(raw)
      if (normalized.project_id !== expectedProjectId || normalized.job_id !== jobId) {
        throw new InvalidJobResponseError(
          'Job status response did not match the requested project or job.',
        )
      }

      inFlightByJobId.delete(jobId)
      if (controllersByJobId.get(jobId) === controller) {
        controllersByJobId.delete(jobId)
      }

      const updated = {
        ...current,
        ...normalized,
        _needsCompletionSync: false,
        isPolling: false,
        pollError: '',
        pollErrorRetryable: false,
        transientErrors: 0,
      }
      jobsById.set(jobId, updated)
      jobIdByImageId.set(updated.image_id, updated.job_id)
      syncJobToStorage(updated)
      emitSnapshot()

      if (updated.status === JOB_STATUSES.SUCCEEDED) {
        clearJobRuntime(jobId)
        await finalizeSucceededJob(updated, expectedGeneration, expectedProjectId)
      } else if (updated.status === JOB_STATUSES.FAILED) {
        clearJobRuntime(jobId)
        onJobFailed?.({ ...updated })
      } else {
        scheduleNextPoll(jobId, expectedGeneration, expectedProjectId, pollIntervalMs)
      }
    } catch (err) {
      inFlightByJobId.delete(jobId)
      if (controllersByJobId.get(jobId) === controller) {
        controllersByJobId.delete(jobId)
      }
      if (isAbortError(err) || controller.signal.aborted) {
        return
      }
      if (!isCurrent(expectedGeneration, expectedProjectId)) return
      const current = jobsById.get(jobId)
      if (!current) return
      if (isTerminalJobStatus(current.status) && !current._needsCompletionSync) return

      const retryable = isRetryableJobPollError(err)
      if (!retryable) {
        clearJobRuntime(jobId)
        if (err?.status === 404) {
          deleteJobFromStorage(current.project_id, current.job_id)
        }
        jobsById.set(jobId, {
          ...current,
          _needsCompletionSync: false,
          isPolling: false,
          pollError: err?.message || 'Could not check inference job status.',
          pollErrorRetryable: false,
        })
        emitSnapshot()
        return
      }

      const nextFailures = (current.transientErrors || 0) + 1
      if (nextFailures >= maxTransientErrors) {
        jobsById.set(jobId, {
          ...current,
          isPolling: false,
          transientErrors: nextFailures,
          pollError:
            err?.message || 'Temporary error while checking analysis status.',
          pollErrorRetryable: true,
        })
        emitSnapshot()
        return
      }

      jobsById.set(jobId, {
        ...current,
        isPolling: false,
        transientErrors: nextFailures,
        pollError: '',
        pollErrorRetryable: false,
      })
      emitSnapshot()
      const backoffFactor = Math.min(nextFailures + 1, 3)
      scheduleNextPoll(
        jobId,
        expectedGeneration,
        expectedProjectId,
        pollIntervalMs * backoffFactor,
      )
    } finally {
      inFlightByJobId.delete(jobId)
      if (controllersByJobId.get(jobId) === controller) {
        controllersByJobId.delete(jobId)
      }
    }
  }

  function restoreStoredEntries(entries) {
    if (disposed || !activeProjectId || !Array.isArray(entries)) {
      return []
    }
    const restored = []
    for (const rawEntry of entries) {
      if (!rawEntry || rawEntry.project_id !== activeProjectId) continue
      if (jobsById.has(rawEntry.job_id)) continue
      const needsSync =
        rawEntry.status === JOB_STATUSES.QUEUED ||
        rawEntry.status === JOB_STATUSES.PROCESSING ||
        rawEntry.status === JOB_STATUSES.SUCCEEDED

      const record = {
        ...rawEntry,
        artifacts: null,
        _needsCompletionSync: rawEntry.status === JOB_STATUSES.SUCCEEDED,
        isPolling: false,
        pollError: '',
        pollErrorRetryable: false,
        transientErrors: 0,
      }
      jobsById.set(record.job_id, record)
      jobIdByImageId.set(record.image_id, record.job_id)
      restored.push({ ...record })

      if (needsSync) {
        // Re-query backend for restored active/unconfirmed jobs before continuing
        scheduleNextPoll(record.job_id, generation, activeProjectId, 0)
      }
    }
    if (restored.length > 0) {
      emitSnapshot()
    }
    return restored
  }

  return {
    getActiveProjectId() {
      return activeProjectId
    },

    isDisposed() {
      return disposed
    },

    setActiveProject(projectId) {
      const normalizedId = projectId ? String(projectId) : null
      if (normalizedId === activeProjectId && !disposed) {
        return
      }
      generation += 1
      activeProjectId = normalizedId
      resetAllRuntime()
      const restored =
        persist && normalizedId
          ? restoreStoredEntries(loadStoredJobsForProject(normalizedId, storage))
          : []
      if (restored.length === 0) {
        emitSnapshot()
      }
    },

    restoreJobs(entries) {
      return restoreStoredEntries(entries)
    },

    trackAcceptedUpload(uploadResponse) {
      if (disposed) return null
      const accepted = normalizeUploadAcceptedResponse(uploadResponse)
      if (!activeProjectId || accepted.project_id !== activeProjectId) {
        return null
      }

      const existing = jobsById.get(accepted.job_id)
      const nextStatus = resolveReplaySafeJobStatus(existing?.status, accepted.job_status)

      const record = {
        project_id: accepted.project_id,
        job_id: accepted.job_id,
        image_id: accepted.image_id,
        inspection_id: accepted.inspection_id,
        original_filename: accepted.original_filename,
        zone_id: accepted.zone_id,
        zone_name: accepted.zone_name,
        notes: accepted.notes,
        status: nextStatus,
        prompt_profile: accepted.prompt_profile,
        processing_version: accepted.processing_version,
        attempts: existing?.attempts ?? 0,
        max_attempts: existing?.max_attempts ?? 0,
        created_at: existing?.created_at ?? accepted.uploaded_at,
        started_at: existing?.started_at ?? null,
        completed_at: existing?.completed_at ?? null,
        error_code: existing?.error_code ?? null,
        artifacts: existing?.artifacts ?? null,
        idempotent_replay: accepted.idempotent_replay,
        _needsCompletionSync: false,
        isPolling: false,
        pollError: '',
        pollErrorRetryable: false,
        transientErrors: 0,
      }

      jobsById.set(record.job_id, record)
      jobIdByImageId.set(record.image_id, record.job_id)
      syncJobToStorage(record)
      emitSnapshot()

      if (!isTerminalJobStatus(record.status)) {
        scheduleNextPoll(record.job_id, generation, activeProjectId, firstPollDelay)
      }
      return { ...record }
    },

    retryPolling(jobId) {
      const current = jobsById.get(jobId)
      if (!current || disposed || activeProjectId !== current.project_id) {
        return false
      }
      if ((isTerminalJobStatus(current.status) && !current._needsCompletionSync) || inFlightByJobId.has(jobId)) {
        return false
      }
      jobsById.set(jobId, {
        ...current,
        pollError: '',
        pollErrorRetryable: false,
        transientErrors: 0,
      })
      emitSnapshot()
      void pollOnce(jobId, generation, activeProjectId)
      return true
    },

    getJob(jobId) {
      const entry = jobsById.get(jobId)
      return entry ? { ...entry } : null
    },

    getJobByImageId(imageId) {
      const jobId = jobIdByImageId.get(imageId)
      if (!jobId) return null
      return this.getJob(jobId)
    },

    dispose() {
      disposed = true
      generation += 1
      activeProjectId = null
      resetAllRuntime()
    },
  }
}
