export class ApiError extends Error {
  constructor(message, status) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

export class InvalidJobResponseError extends Error {
  constructor(message = 'Received an invalid inference job response from server.') {
    super(message)
    this.name = 'InvalidJobResponseError'
    this.retryable = false
  }
}

async function parseErrorDetail(response, fallback) {
  try {
    const payload = await response.json()
    if (typeof payload?.detail === 'string' && payload.detail.trim()) {
      return payload.detail
    }
    if (Array.isArray(payload?.detail) && payload.detail.length > 0) {
      return payload.detail.map((item) => item.msg || String(item)).join(' ')
    }
  } catch {
    // Response body is not JSON
  }
  return fallback
}

async function apiRequest(url, options = {}, fallbackError = 'Request failed.') {
  const response = await fetch(url, {
    credentials: 'include',
    ...options,
  })

  if (response.status === 204) {
    return null
  }

  if (!response.ok) {
    const detail = await parseErrorDetail(response, fallbackError)
    throw new ApiError(detail, response.status)
  }

  return response.json()
}

export const PROMPT_PROFILE_OPTIONS = [
  { value: 'general', label: 'General site', hint: 'Workers, excavators, cranes, trucks, buildings' },
  { value: 'structural', label: 'Structural', hint: 'Columns, beams, slabs, rebar, formwork' },
  { value: 'earthwork', label: 'Earthwork', hint: 'Excavation, soil piles, trenches, foundation pits' },
  { value: 'equipment', label: 'Equipment', hint: 'Cranes, excavators, dump trucks, mixers, workers' },
  { value: 'masonry', label: 'Masonry', hint: 'Brick walls, block walls, plastered walls' },
]

export function getHealth() {
  return apiRequest('/health', {}, 'Health check unavailable.')
}

export function getCurrentUser() {
  return apiRequest('/api/v1/auth/me', {}, 'Not authenticated.')
}

export function logoutUser() {
  return apiRequest('/api/v1/auth/logout', { method: 'POST' }, 'Could not log out.')
}

export function listProjects() {
  return apiRequest('/api/v1/projects', {}, 'Could not load projects.')
}

export function createProject(payload) {
  return apiRequest(
    '/api/v1/projects',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
    'Could not create project.',
  )
}

export function updateProject(projectId, payload) {
  return apiRequest(
    `/api/v1/projects/${projectId}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
    'Could not update project.',
  )
}

export function deleteProject(projectId) {
  return apiRequest(
    `/api/v1/projects/${projectId}`,
    { method: 'DELETE' },
    'Could not delete project.',
  )
}

export function isAbortError(error) {
  return error?.name === 'AbortError'
}

export function listProjectImages(projectId, { signal } = {}) {
  return apiRequest(
    `/api/v1/projects/${projectId}/images`,
    signal ? { signal } : {},
    'Could not load project images.',
  )
}

export function listProjectZones(projectId, { signal } = {}) {
  return apiRequest(
    `/api/v1/projects/${projectId}/zones`,
    signal ? { signal } : {},
    'Could not load construction zones.',
  )
}

export function createProjectZone(projectId, payload) {
  return apiRequest(
    `/api/v1/projects/${projectId}/zones`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
    'Could not create construction zone.',
  )
}

export function updateProjectZone(projectId, zoneId, payload) {
  return apiRequest(
    `/api/v1/projects/${projectId}/zones/${zoneId}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
    'Could not update construction zone.',
  )
}

export function deleteProjectZone(projectId, zoneId) {
  return apiRequest(
    `/api/v1/projects/${projectId}/zones/${zoneId}`,
    { method: 'DELETE' },
    'Could not delete construction zone.',
  )
}

export function listProjectInspections(projectId, { signal } = {}) {
  return apiRequest(
    `/api/v1/projects/${projectId}/inspections`,
    signal ? { signal } : {},
    'Could not load inspection history.',
  )
}

export function isRetryableJobPollError(error) {
  if (
    !error ||
    isAbortError(error) ||
    error instanceof InvalidJobResponseError ||
    error?.name === 'InvalidJobResponseError' ||
    error?.retryable === false
  ) {
    return false
  }
  const status = error.status
  if (typeof status !== 'number') {
    return true
  }
  if (status === 408 || status === 429) {
    return true
  }
  if (status >= 400 && status < 500) {
    return false
  }
  return status >= 500
}

export function getImageAnalysis(projectId, imageId, { signal, url } = {}) {
  const targetUrl =
    typeof url === 'string' && url.startsWith('/api/')
      ? url
      : `/api/v1/projects/${projectId}/images/${imageId}/analysis`
  return apiRequest(
    targetUrl,
    signal ? { signal } : {},
    'Saved analysis could not be loaded.',
  )
}

export function getProjectJobStatus(projectId, jobId, { signal } = {}) {
  return apiRequest(
    `/api/v1/projects/${projectId}/jobs/${jobId}`,
    signal ? { signal } : {},
    'Could not check inference job status.',
  )
}

export function uploadInspectionImage({
  projectId,
  file,
  zoneId,
  notes,
  promptProfile,
  idempotencyKey,
  signal,
}) {
  const formData = new FormData()
  formData.append('project_id', projectId)
  formData.append('file', file)
  if (zoneId) formData.append('zone_id', zoneId)
  if (notes && notes.trim()) formData.append('notes', notes.trim())
  if (promptProfile) formData.append('prompt_profile', promptProfile)

  const trimmedKey = typeof idempotencyKey === 'string' ? idempotencyKey.trim() : ''
  const options = {
    method: 'POST',
    body: formData,
  }
  if (trimmedKey) {
    options.headers = { 'Idempotency-Key': trimmedKey }
  }
  if (signal) {
    options.signal = signal
  }

  return apiRequest('/api/v1/images/upload', options, 'Image upload failed.')
}

export function projectImageUrl(projectId, imageId, variant = 'original') {
  const suffix =
    variant === 'annotated'
      ? 'annotated'
      : variant === 'overlay'
        ? 'overlay'
        : 'file'
  return `/api/v1/projects/${projectId}/images/${imageId}/${suffix}`
}
