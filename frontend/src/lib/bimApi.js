import { ApiError } from './api.js'
import { fetchAllBimElementsIndex } from './bimSelection.js'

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
    // Non-JSON response body
  }
  return fallback
}

async function bimRequest(url, options = {}, fallbackError = 'BIM request failed.') {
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

export function listBimModels(projectId, { limit = 50, offset = 0, signal } = {}) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
  return bimRequest(
    `/api/v1/projects/${projectId}/bim/models?${params.toString()}`,
    { signal },
    'Could not load BIM models.',
  )
}

export function listBimVersions(modelId, { signal } = {}) {
  return bimRequest(
    `/api/v1/bim/models/${modelId}/versions`,
    { signal },
    'Could not load BIM model versions.',
  )
}

export function getBimVersion(versionId, { signal } = {}) {
  return bimRequest(
    `/api/v1/bim/versions/${versionId}`,
    { signal },
    'Could not load BIM version details.',
  )
}

export function getBimJob(jobId, { signal } = {}) {
  return bimRequest(
    `/api/v1/bim/jobs/${jobId}`,
    { signal },
    'Could not load BIM processing job status.',
  )
}

export async function fetchBimGeometryBuffer(versionId, { signal } = {}) {
  const response = await fetch(`/api/v1/bim/versions/${versionId}/geometry`, {
    credentials: 'include',
    signal,
  })
  if (!response.ok) {
    const detail = await parseErrorDetail(response, 'Could not load BIM 3D geometry.')
    throw new ApiError(detail, response.status)
  }
  return response.arrayBuffer()
}

export function listBimStoreys(versionId, { signal } = {}) {
  return bimRequest(
    `/api/v1/bim/versions/${versionId}/storeys`,
    { signal },
    'Could not load BIM storeys.',
  )
}

export function listBimElements(
  versionId,
  { limit = 100, offset = 0, ifcClass, storeyId, q, signal } = {},
) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
  if (ifcClass) params.set('ifc_class', ifcClass)
  if (storeyId) params.set('storey_id', storeyId)
  if (q) params.set('q', q)
  return bimRequest(
    `/api/v1/bim/versions/${versionId}/elements?${params.toString()}`,
    { signal },
    'Could not load BIM elements.',
  )
}

export function listAllBimElementsIndex(versionId, { pageSize = 500, signal } = {}) {
  return fetchAllBimElementsIndex(versionId, {
    pageSize,
    signal,
    fetchPage: ({ limit, offset, signal: pageSignal }) =>
      listBimElements(versionId, { limit, offset, signal: pageSignal }),
  })
}

export function getBimElementDetail(versionId, globalId, { signal } = {}) {
  return bimRequest(
    `/api/v1/bim/versions/${versionId}/elements/${encodeURIComponent(globalId)}`,
    { signal },
    'Could not load BIM element details.',
  )
}

export function uploadBimModel(projectId, { file, name, description, signal } = {}) {
  const formData = new FormData()
  formData.append('file', file)
  if (typeof name === 'string' && name.trim()) {
    formData.append('name', name.trim())
  }
  if (typeof description === 'string' && description.trim()) {
    formData.append('description', description.trim())
  }
  // Do NOT set Content-Type manually; browser sets the multipart boundary.
  return bimRequest(
    `/api/v1/projects/${projectId}/bim/models`,
    {
      method: 'POST',
      body: formData,
      signal,
    },
    'Could not upload IFC model.',
  )
}
