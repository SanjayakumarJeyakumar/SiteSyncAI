/**
 * Safe, versioned same-browser persistence for active/failed inference jobs.
 *
 * Stores ONLY minimal job tracking metadata (never auth tokens, cookies,
 * raw uploaded bytes, saved_filename, or full artifact JSON).
 * Cross-device or cleared-storage recovery requires backend support and is
 * outside this module's scope.
 */
export const INFERENCE_JOBS_STORAGE_KEY = 'sitesyncai:inference-jobs:v1'
const VALID_STATUSES = new Set(['queued', 'processing', 'succeeded', 'failed'])

function resolveStorage(explicitStorage) {
  if (explicitStorage !== undefined) {
    return explicitStorage
  }
  try {
    if (typeof globalThis !== 'undefined' && globalThis.sessionStorage) {
      return globalThis.sessionStorage
    }
  } catch {
    return null
  }
  return null
}

function sanitizeStoredJob(raw) {
  if (!raw || typeof raw !== 'object') {
    return null
  }
  const projectId = typeof raw.project_id === 'string' ? raw.project_id.trim() : ''
  const jobId = typeof raw.job_id === 'string' ? raw.job_id.trim() : ''
  const imageId = typeof raw.image_id === 'string' ? raw.image_id.trim() : ''
  const status = typeof raw.status === 'string' ? raw.status.trim() : ''

  if (!projectId || !jobId || !imageId || !VALID_STATUSES.has(status)) {
    return null
  }

  return {
    project_id: projectId,
    job_id: jobId,
    image_id: imageId,
    inspection_id: typeof raw.inspection_id === 'string' && raw.inspection_id.trim()
      ? raw.inspection_id.trim()
      : null,
    status,
    original_filename: typeof raw.original_filename === 'string' ? raw.original_filename : '',
    zone_id: typeof raw.zone_id === 'string' && raw.zone_id.trim() ? raw.zone_id.trim() : null,
    zone_name: typeof raw.zone_name === 'string' && raw.zone_name.trim() ? raw.zone_name : null,
    prompt_profile: typeof raw.prompt_profile === 'string' ? raw.prompt_profile : null,
    processing_version: typeof raw.processing_version === 'string' ? raw.processing_version : null,
    attempts: typeof raw.attempts === 'number' && Number.isFinite(raw.attempts) ? raw.attempts : 0,
    max_attempts: typeof raw.max_attempts === 'number' && Number.isFinite(raw.max_attempts) ? raw.max_attempts : 0,
    created_at: typeof raw.created_at === 'string' ? raw.created_at : null,
    started_at: typeof raw.started_at === 'string' ? raw.started_at : null,
    completed_at: typeof raw.completed_at === 'string' ? raw.completed_at : null,
    error_code: typeof raw.error_code === 'string' && raw.error_code.trim() ? raw.error_code.trim() : null,
  }
}

function readAllStoredMap(storageOverride) {
  const storage = resolveStorage(storageOverride)
  if (!storage) return {}
  try {
    const rawText = storage.getItem(INFERENCE_JOBS_STORAGE_KEY)
    if (!rawText) return {}
    const parsed = JSON.parse(rawText)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return {}
    }
    const entries = parsed.jobs && typeof parsed.jobs === 'object' && !Array.isArray(parsed.jobs)
      ? parsed.jobs
      : {}
    const clean = {}
    for (const item of Object.values(entries)) {
      const sanitized = sanitizeStoredJob(item)
      if (sanitized) {
        clean[makeEntryKey(sanitized.project_id, sanitized.job_id)] = sanitized
      }
    }
    return clean
  } catch {
    return {}
  }
}

function writeAllStoredMap(jobsMap, storageOverride) {
  const storage = resolveStorage(storageOverride)
  if (!storage) return false
  try {
    const entries = Object.entries(jobsMap)
    if (entries.length === 0) {
      storage.removeItem(INFERENCE_JOBS_STORAGE_KEY)
      return true
    }
    storage.setItem(
      INFERENCE_JOBS_STORAGE_KEY,
      JSON.stringify({ version: 1, jobs: jobsMap }),
    )
    return true
  } catch {
    return false
  }
}

function makeEntryKey(projectId, jobId) {
  return `${projectId}:${jobId}`
}

export function loadStoredJobsForProject(projectId, storageOverride) {
  const normalizedProjectId = projectId ? String(projectId).trim() : ''
  if (!normalizedProjectId) return []
  const all = readAllStoredMap(storageOverride)
  return Object.values(all).filter((item) => item.project_id === normalizedProjectId)
}

export function upsertStoredJob(job, storageOverride) {
  const sanitized = sanitizeStoredJob(job)
  if (!sanitized) return false
  const all = readAllStoredMap(storageOverride)
  all[makeEntryKey(sanitized.project_id, sanitized.job_id)] = sanitized
  return writeAllStoredMap(all, storageOverride)
}

export function removeStoredJob(projectId, jobId, storageOverride) {
  const normalizedProjectId = projectId ? String(projectId).trim() : ''
  const normalizedJobId = jobId ? String(jobId).trim() : ''
  if (!normalizedProjectId || !normalizedJobId) return false
  const all = readAllStoredMap(storageOverride)
  const key = makeEntryKey(normalizedProjectId, normalizedJobId)
  if (!(key in all)) return false
  delete all[key]
  return writeAllStoredMap(all, storageOverride)
}

export function clearStoredJobsForProject(projectId, storageOverride) {
  const normalizedProjectId = projectId ? String(projectId).trim() : ''
  if (!normalizedProjectId) return false
  const all = readAllStoredMap(storageOverride)
  let changed = false
  for (const [key, item] of Object.entries(all)) {
    if (item.project_id === normalizedProjectId) {
      delete all[key]
      changed = true
    }
  }
  return changed ? writeAllStoredMap(all, storageOverride) : true
}

export function clearAllStoredJobs(storageOverride) {
  const storage = resolveStorage(storageOverride)
  if (!storage) return false
  try {
    storage.removeItem(INFERENCE_JOBS_STORAGE_KEY)
    return true
  } catch {
    return false
  }
}
