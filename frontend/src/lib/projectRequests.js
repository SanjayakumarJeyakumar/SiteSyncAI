import { isAbortError } from './api.js'

const RESOURCES = ['images', 'zones', 'inspections']

/**
 * Coordinates AbortControllers, per-resource monotonic request generations,
 * active project identity, and unmount disposal for project-dependent loaders.
 *
 * Cancellation is treated as an optimization; generation + active project ID
 * checks are the correctness guarantee against out-of-order responses.
 */
export function createProjectRequestController() {
  let activeProjectId = null
  let disposed = false
  const generations = { images: 0, zones: 0, inspections: 0 }
  const controllers = { images: null, zones: null, inspections: null }

  function abortResource(resource) {
    const existing = controllers[resource]
    controllers[resource] = null
    if (existing) {
      existing.abort()
    }
  }

  function invalidateResource(resource) {
    generations[resource] += 1
    abortResource(resource)
  }

  return {
    getActiveProjectId() {
      return activeProjectId
    },

    isDisposed() {
      return disposed
    },

    setActiveProject(projectId) {
      activeProjectId = projectId || null
      for (const resource of RESOURCES) {
        invalidateResource(resource)
      }
    },

    clearResource(resource) {
      invalidateResource(resource)
    },

    begin(resource, projectId) {
      invalidateResource(resource)
      const generation = generations[resource]
      const abortController = new AbortController()
      controllers[resource] = abortController

      return {
        generation,
        signal: abortController.signal,
        isCurrent() {
          return (
            !disposed &&
            activeProjectId === projectId &&
            generations[resource] === generation
          )
        },
        finish() {
          if (controllers[resource] === abortController) {
            controllers[resource] = null
          }
        },
      }
    },

    dispose() {
      disposed = true
      activeProjectId = null
      for (const resource of RESOURCES) {
        invalidateResource(resource)
      }
    },
  }
}

/**
 * Execute one project-scoped loader guarded by generation, project identity,
 * and AbortController. Returns true only if this response committed state.
 */
export async function runGuardedProjectRequest({
  controller,
  resource,
  projectId,
  fetcher,
  onStart,
  onSuccess,
  onError,
  onSettled,
}) {
  if (!controller || controller.isDisposed()) {
    return false
  }

  // Only start if this request targets the currently active project.
  if (controller.getActiveProjectId() !== projectId) {
    return false
  }

  const request = controller.begin(resource, projectId)
  onStart?.()

  try {
    const data = await fetcher(request.signal)
    if (!request.isCurrent()) {
      return false
    }
    onSuccess(data)
    return true
  } catch (error) {
    if (isAbortError(error) || !request.isCurrent()) {
      return false
    }
    onError?.(error)
    return false
  } finally {
    request.finish()
    if (request.isCurrent()) {
      onSettled?.()
    }
  }
}
