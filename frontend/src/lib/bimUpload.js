export const MAX_IFC_UPLOAD_BYTES = 200 * 1024 * 1024 // 200 MB (matches backend default)

export function deriveModelNameFromFilename(filename) {
  if (typeof filename !== 'string') return ''
  const trimmed = filename.trim()
  if (!trimmed) return ''
  return trimmed.replace(/\.ifc$/i, '').trim()
}

export function formatFileSize(bytes) {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

export function validateIfcFile(file, { maxSizeBytes = MAX_IFC_UPLOAD_BYTES } = {}) {
  if (!file || typeof file.name !== 'string') {
    return { valid: false, error: 'Please select an .ifc file.' }
  }
  const name = file.name.trim()
  if (!name.toLowerCase().endsWith('.ifc')) {
    return {
      valid: false,
      error: 'Only .ifc files are supported. IFCZIP, RVT, DWG, and other formats are not allowed.',
    }
  }
  if (typeof file.size !== 'number' || file.size <= 0) {
    return { valid: false, error: 'The selected IFC file is empty.' }
  }
  if (file.size > maxSizeBytes) {
    return {
      valid: false,
      error: `File size (${formatFileSize(file.size)}) exceeds the maximum limit of ${formatFileSize(maxSizeBytes)}.`,
    }
  }
  return { valid: true, error: '' }
}

export function isTerminalBimJobStatus(status) {
  return status === 'succeeded' || status === 'failed'
}

/**
 * Sequential, non-overlapping BIM processing job poller with AbortController cleanup.
 */
export function createBimJobPoller({
  jobId,
  fetchJob,
  intervalMs = 4000,
  onUpdate,
  onComplete,
  onError,
} = {}) {
  let disposed = false
  let timerId = null
  let activeController = null

  function clearTimer() {
    if (timerId !== null) {
      clearTimeout(timerId)
      timerId = null
    }
  }

  function dispose() {
    disposed = true
    clearTimer()
    if (activeController) {
      activeController.abort()
      activeController = null
    }
  }

  async function tick() {
    if (disposed || !jobId || typeof fetchJob !== 'function') return
    const controller = new AbortController()
    activeController = controller

    try {
      const job = await fetchJob(jobId, { signal: controller.signal })
      if (disposed || controller.signal.aborted) return

      onUpdate?.(job)
      if (isTerminalBimJobStatus(job?.status)) {
        onComplete?.(job)
        return
      }
      timerId = setTimeout(tick, intervalMs)
    } catch (err) {
      if (disposed || err?.name === 'AbortError') return
      onError?.(err)
      // Stop polling on definitive auth/not-found errors.
      if (err?.status === 401 || err?.status === 403 || err?.status === 404) {
        return
      }
      timerId = setTimeout(tick, intervalMs)
    } finally {
      if (activeController === controller) {
        activeController = null
      }
    }
  }

  if (jobId && typeof fetchJob === 'function') {
    timerId = setTimeout(tick, intervalMs)
  }

  return { dispose, pollNow: tick }
}
