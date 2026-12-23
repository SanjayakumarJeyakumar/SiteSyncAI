import { isAbortError } from './api.js'

/**
 * Pure helper for managing image-analysis fetch state safely across
 * initial mount (`initialInspectionId`), re-selection, rapid switching,
 * abort cancellation, and failed API requests.
 */
export function createAnalysisState(overrides = {}) {
  return {
    loading: false,
    error: '',
    data: null,
    imageId: null,
    ...overrides,
  }
}

/**
 * Derive the effective analysis state synchronously during render so that:
 * - An initial mount with `initialInspectionId` or a newly selected image
 *   immediately enters `loading: true` before `/analysis` resolves.
 * - Switching away from a previously loaded image never flashes old data or
 *   "missing artifact" messages.
 * - Active non-succeeded jobs (`queued`, `processing`, `failed`) suppress
 *   premature `/analysis` loading state.
 */
export function resolveEffectiveAnalysisState({
  analysisState,
  selectedImageId,
  selectedJob = null,
}) {
  if (!selectedImageId) {
    return createAnalysisState()
  }
  if (selectedJob && selectedJob.status !== 'succeeded') {
    return createAnalysisState({
      loading: false,
      error: '',
      data: null,
      imageId: selectedImageId,
    })
  }
  if (!analysisState || analysisState.imageId !== selectedImageId) {
    return createAnalysisState({
      loading: true,
      error: '',
      data: null,
      imageId: selectedImageId,
    })
  }
  return analysisState
}

export async function runGuardedAnalysisFetch({
  requestId,
  getCurrentRequestId,
  fetcher,
  imageId,
  signal,
  onState,
}) {
  onState(createAnalysisState({ loading: true, error: '', data: null, imageId }))
  try {
    const data = await fetcher(imageId, { signal })
    if (signal?.aborted || getCurrentRequestId() !== requestId) return false
    onState(createAnalysisState({ loading: false, error: '', data, imageId }))
    return true
  } catch (err) {
    if (isAbortError(err) || signal?.aborted || getCurrentRequestId() !== requestId) {
      return false
    }
    onState(
      createAnalysisState({
        loading: false,
        error: err?.message || 'Saved analysis could not be loaded.',
        data: null,
        imageId,
      }),
    )
    return false
  }
}
