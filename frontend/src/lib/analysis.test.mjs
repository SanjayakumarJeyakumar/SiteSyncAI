import assert from 'node:assert/strict'
import test from 'node:test'
import {
  createAnalysisState,
  resolveEffectiveAnalysisState,
  runGuardedAnalysisFetch,
} from './analysis.js'

test('successful analysis fetch ends loading and stores detection/overlay flags', async () => {
  const states = []
  let currentId = 1

  const ok = await runGuardedAnalysisFetch({
    requestId: 1,
    getCurrentRequestId: () => currentId,
    imageId: 'img-dji-0032',
    fetcher: async () => ({
      image: { id: 'img-dji-0032', original_filename: 'DJI_0032.jpg' },
      analysis: {
        detection_count: 4,
        segmentation_count: 4,
        has_annotated_image: true,
        has_segmented_overlay: false,
        objects: [{ object_id: 'object_001', label: 'building' }],
      },
    }),
    onState: (next) => states.push(next),
  })

  assert.equal(ok, true)
  assert.equal(states.length, 2)
  assert.equal(states[0].loading, true)
  assert.equal(states[1].loading, false)
  assert.equal(states[1].error, '')
  assert.equal(states[1].data.analysis.detection_count, 4)
  assert.equal(states[1].data.analysis.has_annotated_image, true)
  assert.equal(states[1].data.analysis.has_segmented_overlay, false)
})

test('failed analysis fetch (e.g. 404 no results.json) ends loading with error message', async () => {
  const states = []
  const ok = await runGuardedAnalysisFetch({
    requestId: 1,
    getCurrentRequestId: () => 1,
    imageId: 'img-missing-json',
    fetcher: async () => {
      throw new Error('Saved analysis not found.')
    },
    onState: (next) => states.push(next),
  })

  assert.equal(ok, false)
  assert.equal(states[0].loading, true)
  assert.equal(states[1].loading, false)
  assert.equal(states[1].error, 'Saved analysis not found.')
  assert.equal(states[1].data, null)
})

test('rapid image switching ignores stale response from earlier request', async () => {
  let currentId = 1
  let latestState = createAnalysisState()

  let resolveFirst
  const firstPromise = runGuardedAnalysisFetch({
    requestId: 1,
    getCurrentRequestId: () => currentId,
    imageId: 'img-a',
    fetcher: () => new Promise((resolve) => { resolveFirst = resolve }),
    onState: (next) => { latestState = next },
  })

  currentId = 2
  const secondPromise = runGuardedAnalysisFetch({
    requestId: 2,
    getCurrentRequestId: () => currentId,
    imageId: 'img-b',
    fetcher: async () => ({ analysis: { detection_count: 7 } }),
    onState: (next) => { latestState = next },
  })

  await secondPromise
  assert.equal(latestState.imageId, 'img-b')
  assert.equal(latestState.loading, false)
  assert.equal(latestState.data.analysis.detection_count, 7)

  resolveFirst({ analysis: { detection_count: 1 } })
  const firstResult = await firstPromise
  assert.equal(firstResult, false)
  assert.equal(latestState.imageId, 'img-b')
  assert.equal(latestState.data.analysis.detection_count, 7)
})

test('resolveEffectiveAnalysisState sets immediate loading on initialInspectionId and prevents stale flashes', () => {
  // Initial mount with initialInspectionId -> imageId selected while analysisState is still empty
  const initialEffective = resolveEffectiveAnalysisState({
    analysisState: createAnalysisState(),
    selectedImageId: 'img-initial',
    selectedJob: null,
  })
  assert.equal(initialEffective.loading, true)
  assert.equal(initialEffective.imageId, 'img-initial')
  assert.equal(initialEffective.data, null)

  // Switching to another image immediately enters loading instead of showing previous image data
  const previousLoaded = createAnalysisState({
    loading: false,
    imageId: 'img-1',
    data: { analysis: { detection_count: 3 } },
  })
  const switchedEffective = resolveEffectiveAnalysisState({
    analysisState: previousLoaded,
    selectedImageId: 'img-2',
    selectedJob: null,
  })
  assert.equal(switchedEffective.loading, true)
  assert.equal(switchedEffective.imageId, 'img-2')
  assert.equal(switchedEffective.data, null)

  // Active non-succeeded job suppresses premature /analysis loading
  const queuedEffective = resolveEffectiveAnalysisState({
    analysisState: previousLoaded,
    selectedImageId: 'img-queued',
    selectedJob: { status: 'queued' },
  })
  assert.equal(queuedEffective.loading, false)
  assert.equal(queuedEffective.data, null)
})

test('runGuardedAnalysisFetch passes AbortSignal and ignores aborted requests without setting errors', async () => {
  const controller = new AbortController()
  const states = []
  let receivedSignal = null

  const promise = runGuardedAnalysisFetch({
    requestId: 1,
    getCurrentRequestId: () => 1,
    imageId: 'img-abort',
    signal: controller.signal,
    fetcher: (_id, { signal }) => {
      receivedSignal = signal
      return new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => {
          const err = new Error('The operation was aborted.')
          err.name = 'AbortError'
          reject(err)
        })
      })
    },
    onState: (next) => states.push(next),
  })

  assert.equal(receivedSignal, controller.signal)
  controller.abort()
  const result = await promise
  assert.equal(result, false)
  // Only the initial loading=true emission occurred; aborted request did not set an error state
  assert.equal(states.length, 1)
  assert.equal(states[0].loading, true)
  assert.equal(states[0].error, '')
})
