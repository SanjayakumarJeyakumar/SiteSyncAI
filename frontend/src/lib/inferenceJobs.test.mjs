import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiError, InvalidJobResponseError, isRetryableJobPollError } from './api.js'
import {
  createInferenceJobManager,
  createUploadQueueItems,
  getJobPresentation,
  JOB_STATUSES,
  normalizeJobStatusResponse,
  normalizeUploadAcceptedResponse,
  reconcileUploadQueueAfterBatch,
  resolveReplaySafeJobStatus,
  resolveViewerAssetUrls,
  shouldResetZoneFilterForUpload,
} from './inferenceJobs.js'
import { loadStoredJobsForProject } from './jobStorage.js'

function createMemoryStorage() {
  const store = new Map()
  return {
    getItem(key) {
      return store.has(key) ? store.get(key) : null
    },
    setItem(key, value) {
      store.set(key, String(value))
    },
    removeItem(key) {
      store.delete(key)
    },
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function makeUploadAccepted(overrides = {}) {
  return {
    status: 'accepted',
    project_id: 'proj-1',
    image_id: 'img-db-1',
    inspection_id: 'insp-1',
    job_id: 'job-1',
    job_status: 'queued',
    processing_version: 'v2-gdino-sam2',
    prompt_profile: 'general',
    saved_filename: '99999999-aaaa-bbbb-cccc-111111111111.jpg',
    original_filename: 'DJI_0100.jpg',
    uploaded_at: '2026-12-23T10:00:00Z',
    zone_id: 'zone-1',
    zone_name: 'Zone A',
    notes: 'North slab',
    image_dimensions: { width: 4000, height: 3000 },
    idempotent_replay: false,
    ...overrides,
  }
}

test('normalizeUploadAcceptedResponse handles HTTP 202 payload and keeps image_id distinct from saved_filename', () => {
  const normalized = normalizeUploadAcceptedResponse(makeUploadAccepted())
  assert.equal(normalized.status, 'accepted')
  assert.equal(normalized.image_id, 'img-db-1')
  assert.equal(normalized.saved_filename, '99999999-aaaa-bbbb-cccc-111111111111.jpg')
  assert.notEqual(normalized.image_id, normalized.saved_filename)
  assert.equal(normalized.job_id, 'job-1')
  assert.equal(normalized.job_status, JOB_STATUSES.QUEUED)

  assert.throws(
    () => normalizeUploadAcceptedResponse(makeUploadAccepted({ job_id: '' })),
    /missing required job tracking identifiers/i,
  )
  assert.throws(
    () => normalizeUploadAcceptedResponse(makeUploadAccepted({ job_status: 'done' })),
    /unrecognized job status/i,
  )
})

test('sequential non-overlapping polling transitions queued -> processing -> succeeded and loads artifacts', async () => {
  let activeCalls = 0
  let maxConcurrentCalls = 0
  let pollCount = 0
  let succeededJob = null

  const responses = [
    {
      project_id: 'proj-1',
      job_id: 'job-1',
      image_id: 'img-db-1',
      status: 'queued',
      prompt_profile: 'general',
      processing_version: 'v2-gdino-sam2',
      attempts: 0,
      max_attempts: 3,
      created_at: '2026-12-23T10:00:00Z',
      started_at: null,
      completed_at: null,
      error_code: null,
      artifacts: null,
    },
    {
      project_id: 'proj-1',
      job_id: 'job-1',
      image_id: 'img-db-1',
      status: 'processing',
      prompt_profile: 'general',
      processing_version: 'v2-gdino-sam2',
      attempts: 1,
      max_attempts: 3,
      created_at: '2026-12-23T10:00:00Z',
      started_at: '2026-12-23T10:00:01Z',
      completed_at: null,
      error_code: null,
      artifacts: null,
    },
    {
      project_id: 'proj-1',
      job_id: 'job-1',
      image_id: 'img-db-1',
      status: 'succeeded',
      prompt_profile: 'general',
      processing_version: 'v2-gdino-sam2',
      attempts: 1,
      max_attempts: 3,
      created_at: '2026-12-23T10:00:00Z',
      started_at: '2026-12-23T10:00:01Z',
      completed_at: '2026-12-23T10:00:04Z',
      error_code: null,
      artifacts: {
        original_url: '/api/v1/projects/proj-1/images/img-db-1/file',
        annotated_url: '/api/v1/projects/proj-1/images/img-db-1/annotated',
        overlay_url: null,
        analysis_url: '/api/v1/projects/proj-1/images/img-db-1/analysis',
      },
    },
  ]

  const snapshots = []
  const manager = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 5,
    initialPollDelayMs: 5,
    fetchJobStatus: async (_projectId, _jobId) => {
      activeCalls += 1
      maxConcurrentCalls = Math.max(maxConcurrentCalls, activeCalls)
      await sleep(8)
      activeCalls -= 1
      const index = Math.min(pollCount, responses.length - 1)
      pollCount += 1
      return responses[index]
    },
    onJobsChange: (snapshot) => snapshots.push(snapshot),
    onJobSucceeded: (job) => {
      succeededJob = job
    },
  })

  manager.setActiveProject('proj-1')
  manager.trackAcceptedUpload(makeUploadAccepted())

  for (let i = 0; i < 30 && !succeededJob; i += 1) {
    await sleep(15)
  }

  assert.equal(maxConcurrentCalls, 1)
  assert.equal(pollCount, 3)
  assert.ok(succeededJob)
  assert.equal(succeededJob.status, JOB_STATUSES.SUCCEEDED)

  const urls = resolveViewerAssetUrls({
    projectId: 'proj-1',
    imageId: 'img-db-1',
    analysis: null,
    jobEntry: manager.getJobByImageId('img-db-1'),
  })
  assert.equal(urls.originalUrl, '/api/v1/projects/proj-1/images/img-db-1/file')
  assert.equal(urls.annotatedUrl, '/api/v1/projects/proj-1/images/img-db-1/annotated')
  assert.equal(urls.overlayUrl, null)
  assert.equal(urls.analysisUrl, '/api/v1/projects/proj-1/images/img-db-1/analysis')

  // Verify no further polling happens after terminal state
  await sleep(30)
  assert.equal(pollCount, 3)
  manager.dispose()
})

test('failed job stops polling and error_code on queued retry is not treated as failure', async () => {
  const retryQueued = normalizeJobStatusResponse({
    project_id: 'proj-1',
    job_id: 'job-r',
    image_id: 'img-r',
    status: 'queued',
    attempts: 1,
    max_attempts: 3,
    error_code: 'WORKER_LEASE_EXPIRED',
    artifacts: null,
  })
  const queuedPresentation = getJobPresentation(retryQueued)
  assert.equal(queuedPresentation.label, 'Re-queued')
  assert.equal(queuedPresentation.tone, 'warn')

  let pollCount = 0
  let failedJob = null
  const manager = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 5,
    initialPollDelayMs: 5,
    fetchJobStatus: async () => {
      pollCount += 1
      return {
        project_id: 'proj-1',
        job_id: 'job-1',
        image_id: 'img-db-1',
        status: 'failed',
        attempts: 3,
        max_attempts: 3,
        error_code: 'INFERENCE_RUNTIME_ERROR',
        artifacts: null,
      }
    },
    onJobFailed: (job) => {
      failedJob = job
    },
  })

  manager.setActiveProject('proj-1')
  manager.trackAcceptedUpload(makeUploadAccepted())

  await sleep(50)
  assert.equal(pollCount, 1)
  assert.ok(failedJob)
  assert.equal(failedJob.status, JOB_STATUSES.FAILED)
  assert.equal(getJobPresentation(failedJob).detail, 'Analysis failed (INFERENCE_RUNTIME_ERROR).')

  const urls = resolveViewerAssetUrls({
    projectId: 'proj-1',
    imageId: 'img-db-1',
    analysis: { has_annotated_image: true },
    jobEntry: failedJob,
  })
  assert.equal(urls.annotatedUrl, null)
  assert.equal(urls.overlayUrl, null)
  manager.dispose()
})

test('401/403/404 stop polling immediately while bounded 5xx retries can recover via retryPolling', async () => {
  assert.equal(isRetryableJobPollError(new ApiError('Not found', 404)), false)
  assert.equal(isRetryableJobPollError(new ApiError('Forbidden', 403)), false)
  assert.equal(isRetryableJobPollError(new ApiError('Server busy', 503)), true)
  assert.equal(isRetryableJobPollError(new TypeError('Failed to fetch')), true)

  const abortErr = new Error('Aborted')
  abortErr.name = 'AbortError'
  assert.equal(isRetryableJobPollError(abortErr), false)

  // Non-retryable 404 stops after 1 attempt
  let calls404 = 0
  const m1 = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 5,
    initialPollDelayMs: 2,
    fetchJobStatus: async () => {
      calls404 += 1
      throw new ApiError('Inference job not found.', 404)
    },
  })
  m1.setActiveProject('proj-1')
  m1.trackAcceptedUpload(makeUploadAccepted())
  await sleep(40)
  assert.equal(calls404, 1)
  assert.equal(m1.getJob('job-1').pollError, 'Inference job not found.')
  assert.equal(m1.getJob('job-1').pollErrorRetryable, false)
  m1.dispose()

  // Transient 503 stops after maxTransientErrors=2, then recovers via retryPolling()
  let calls503 = 0
  const m2 = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 4,
    initialPollDelayMs: 2,
    maxTransientErrors: 2,
    fetchJobStatus: async () => {
      calls503 += 1
      if (calls503 <= 2) {
        throw new ApiError('Service temporarily unavailable', 503)
      }
      return {
        project_id: 'proj-1',
        job_id: 'job-1',
        image_id: 'img-db-1',
        status: 'succeeded',
        attempts: 1,
        max_attempts: 3,
        artifacts: {
          original_url: '/api/v1/projects/proj-1/images/img-db-1/file',
          annotated_url: '/api/v1/projects/proj-1/images/img-db-1/annotated',
          overlay_url: '/api/v1/projects/proj-1/images/img-db-1/overlay',
          analysis_url: '/api/v1/projects/proj-1/images/img-db-1/analysis',
        },
      }
    },
  })
  m2.setActiveProject('proj-1')
  m2.trackAcceptedUpload(makeUploadAccepted())
  await sleep(60)
  assert.equal(calls503, 2)
  assert.equal(m2.getJob('job-1').pollErrorRetryable, true)

  assert.equal(m2.retryPolling('job-1'), true)
  await sleep(25)
  assert.equal(calls503, 3)
  assert.equal(m2.getJob('job-1').status, JOB_STATUSES.SUCCEEDED)
  m2.dispose()
})

test('project switch aborts in-flight poll and blocks stale Project A completion from affecting Project B', async () => {
  let resolveProjectAPoll
  let abortedProjectA = false

  const manager = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 5,
    initialPollDelayMs: 2,
    fetchJobStatus: (projectId, _jobId, { signal }) => {
      if (projectId === 'proj-a') {
        signal.addEventListener('abort', () => {
          abortedProjectA = true
        })
        return new Promise((resolve) => {
          resolveProjectAPoll = resolve
        })
      }
      return Promise.resolve({
        project_id: 'proj-b',
        job_id: 'job-b',
        image_id: 'img-b',
        status: 'processing',
        attempts: 1,
        max_attempts: 3,
        artifacts: null,
      })
    },
  })

  manager.setActiveProject('proj-a')
  manager.trackAcceptedUpload(makeUploadAccepted({ project_id: 'proj-a', job_id: 'job-a', image_id: 'img-a' }))
  await sleep(15)

  manager.setActiveProject('proj-b')
  assert.equal(abortedProjectA, true)
  assert.equal(manager.getJob('job-a'), null)

  // Track stale Project A upload against Project B — ignored
  assert.equal(
    manager.trackAcceptedUpload(makeUploadAccepted({ project_id: 'proj-a', job_id: 'job-stale', image_id: 'img-stale' })),
    null,
  )

  manager.trackAcceptedUpload(makeUploadAccepted({ project_id: 'proj-b', job_id: 'job-b', image_id: 'img-b' }))
  await sleep(20)
  assert.equal(manager.getJob('job-b').status, JOB_STATUSES.PROCESSING)

  // Resolving stale Project A promise does nothing
  resolveProjectAPoll?.({
    project_id: 'proj-a',
    job_id: 'job-a',
    image_id: 'img-a',
    status: 'succeeded',
    attempts: 1,
    max_attempts: 3,
    artifacts: null,
  })
  await sleep(15)
  assert.equal(manager.getJob('job-a'), null)
  assert.equal(manager.getJob('job-b').status, JOB_STATUSES.PROCESSING)

  manager.dispose()
})

test('multiple jobs in the same project update independently and legacy records stay compatible', async () => {
  const manager = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 5,
    initialPollDelayMs: 2,
    fetchJobStatus: async (_projectId, jobId) => {
      if (jobId === 'job-1') {
        return {
          project_id: 'proj-1',
          job_id: 'job-1',
          image_id: 'img-1',
          status: 'succeeded',
          attempts: 1,
          max_attempts: 3,
          artifacts: {
            original_url: '/api/v1/projects/proj-1/images/img-1/file',
            annotated_url: '/api/v1/projects/proj-1/images/img-1/annotated',
            overlay_url: '/api/v1/projects/proj-1/images/img-1/overlay',
            analysis_url: '/api/v1/projects/proj-1/images/img-1/analysis',
          },
        }
      }
      return {
        project_id: 'proj-1',
        job_id: 'job-2',
        image_id: 'img-2',
        status: 'failed',
        attempts: 3,
        max_attempts: 3,
        error_code: 'MODEL_OOM',
        artifacts: null,
      }
    },
  })

  manager.setActiveProject('proj-1')
  manager.trackAcceptedUpload(makeUploadAccepted({ job_id: 'job-1', image_id: 'img-1' }))
  manager.trackAcceptedUpload(makeUploadAccepted({ job_id: 'job-2', image_id: 'img-2' }))

  await sleep(40)
  assert.equal(manager.getJobByImageId('img-1').status, JOB_STATUSES.SUCCEEDED)
  assert.equal(manager.getJobByImageId('img-2').status, JOB_STATUSES.FAILED)
  assert.equal(manager.getJobByImageId('img-2').error_code, 'MODEL_OOM')

  const legacyUrls = resolveViewerAssetUrls({
    projectId: 'proj-1',
    imageId: 'legacy-img-99',
    analysis: { has_annotated_image: true, has_segmented_overlay: false },
    jobEntry: null,
  })
  assert.equal(legacyUrls.originalUrl, '/api/v1/projects/proj-1/images/legacy-img-99/file')
  assert.equal(legacyUrls.annotatedUrl, '/api/v1/projects/proj-1/images/legacy-img-99/annotated')
  assert.equal(legacyUrls.overlayUrl, null)

  manager.dispose()
})

test('malformed HTTP 200 response and project_id/job_id mismatch stop polling immediately without retries', async () => {
  assert.equal(isRetryableJobPollError(new InvalidJobResponseError('Bad payload')), false)

  let invalidStatusCalls = 0
  const mInvalid = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 4,
    initialPollDelayMs: 2,
    maxTransientErrors: 4,
    fetchJobStatus: async () => {
      invalidStatusCalls += 1
      return { project_id: 'proj-1', job_id: 'job-1', image_id: 'img-db-1', status: 'not_a_real_status' }
    },
  })
  mInvalid.setActiveProject('proj-1')
  mInvalid.trackAcceptedUpload(makeUploadAccepted())
  await sleep(50)
  assert.equal(invalidStatusCalls, 1)
  assert.equal(mInvalid.getJob('job-1').pollErrorRetryable, false)
  assert.match(mInvalid.getJob('job-1').pollError, /unrecognized status/i)
  assert.equal(getJobPresentation(mInvalid.getJob('job-1')).label, 'Status error')
  assert.equal(getJobPresentation(mInvalid.getJob('job-1')).showSpinner, false)
  mInvalid.dispose()

  let mismatchCalls = 0
  const mMismatch = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 4,
    initialPollDelayMs: 2,
    fetchJobStatus: async () => {
      mismatchCalls += 1
      return {
        project_id: 'proj-OTHER',
        job_id: 'job-1',
        image_id: 'img-db-1',
        status: 'succeeded',
        attempts: 1,
        max_attempts: 3,
      }
    },
  })
  mMismatch.setActiveProject('proj-1')
  mMismatch.trackAcceptedUpload(makeUploadAccepted())
  await sleep(40)
  assert.equal(mismatchCalls, 1)
  assert.equal(mMismatch.getJob('job-1').pollErrorRetryable, false)
  assert.match(mMismatch.getJob('job-1').pollError, /did not match/i)
  mMismatch.dispose()
})

test('401/403 stop polling immediately and 408/429 use bounded retries', async () => {
  for (const statusCode of [401, 403]) {
    let calls = 0
    const m = createInferenceJobManager({
      persist: false,
      pollIntervalMs: 4,
      initialPollDelayMs: 2,
      fetchJobStatus: async () => {
        calls += 1
        throw new ApiError(`HTTP ${statusCode}`, statusCode)
      },
    })
    m.setActiveProject('proj-1')
    m.trackAcceptedUpload(makeUploadAccepted())
    await sleep(35)
    assert.equal(calls, 1)
    assert.equal(m.getJob('job-1').pollErrorRetryable, false)
    m.dispose()
  }

  for (const statusCode of [408, 429]) {
    let calls = 0
    const m = createInferenceJobManager({
      persist: false,
      pollIntervalMs: 3,
      initialPollDelayMs: 2,
      maxTransientErrors: 2,
      fetchJobStatus: async () => {
        calls += 1
        throw new ApiError(`HTTP ${statusCode}`, statusCode)
      },
    })
    m.setActiveProject('proj-1')
    m.trackAcceptedUpload(makeUploadAccepted())
    await sleep(45)
    assert.equal(calls, 2)
    assert.equal(m.getJob('job-1').pollErrorRetryable, true)
    m.dispose()
  }
})

test('dispose aborts active request and ignores already-resolved stale microtask payloads', async () => {
  let aborted = false
  let resolveImmediate = null
  let jobsChangeAfterDispose = 0

  const manager = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 5,
    initialPollDelayMs: 1,
    fetchJobStatus: (_p, _j, { signal }) => {
      signal.addEventListener('abort', () => {
        aborted = true
      })
      return new Promise((resolve) => {
        resolveImmediate = resolve
      })
    },
    onJobsChange: () => {
      if (manager.isDisposed()) {
        jobsChangeAfterDispose += 1
      }
    },
  })

  manager.setActiveProject('proj-1')
  manager.trackAcceptedUpload(makeUploadAccepted())
  await sleep(10)

  // Resolve right before disposing to test microtask race
  resolveImmediate?.({
    project_id: 'proj-1',
    job_id: 'job-1',
    image_id: 'img-db-1',
    status: 'succeeded',
    attempts: 1,
    max_attempts: 3,
  })
  manager.dispose()
  await sleep(20)

  assert.equal(aborted, true)
  assert.equal(manager.isDisposed(), true)
  assert.equal(jobsChangeAfterDispose, 0)
})

test('idempotent upload replay never regresses processing or terminal status back to queued', async () => {
  assert.equal(resolveReplaySafeJobStatus('processing', 'queued'), 'processing')
  assert.equal(resolveReplaySafeJobStatus('succeeded', 'queued'), 'succeeded')
  assert.equal(resolveReplaySafeJobStatus('failed', 'processing'), 'failed')
  assert.equal(resolveReplaySafeJobStatus('queued', 'processing'), 'processing')

  let pollStep = 0
  const manager = createInferenceJobManager({
    persist: false,
    pollIntervalMs: 50,
    initialPollDelayMs: 2,
    fetchJobStatus: async () => {
      pollStep += 1
      return {
        project_id: 'proj-1',
        job_id: 'job-1',
        image_id: 'img-db-1',
        status: 'processing',
        attempts: 1,
        max_attempts: 3,
      }
    },
  })

  manager.setActiveProject('proj-1')
  manager.trackAcceptedUpload(makeUploadAccepted())
  await sleep(15)
  assert.equal(pollStep, 1)
  assert.equal(manager.getJob('job-1').status, JOB_STATUSES.PROCESSING)

  // Replaying an idempotent upload response returning `queued` must keep `processing`
  const afterReplay = manager.trackAcceptedUpload(
    makeUploadAccepted({ job_status: 'queued', idempotent_replay: true }),
  )
  assert.equal(afterReplay.status, JOB_STATUSES.PROCESSING)
  manager.dispose()
})

test('sessionStorage persistence restores non-terminal and failed jobs, re-queries backend, and cleans up only after completion succeeds', async () => {
  const storage = createMemoryStorage()
  let firstManagerPolls = 0

  const m1 = createInferenceJobManager({
    storage,
    pollIntervalMs: 100,
    initialPollDelayMs: 50,
    fetchJobStatus: async () => {
      firstManagerPolls += 1
      return {
        project_id: 'proj-1',
        job_id: 'job-1',
        image_id: 'img-db-1',
        status: 'queued',
        attempts: 0,
        max_attempts: 3,
      }
    },
  })
  m1.setActiveProject('proj-1')
  m1.trackAcceptedUpload(makeUploadAccepted({ job_id: 'job-1', image_id: 'img-db-1' }))
  assert.equal(loadStoredJobsForProject('proj-1', storage).length, 1)
  m1.dispose()
  assert.equal(firstManagerPolls, 0)

  // Simulate navigation return or browser reload with a fresh manager where completion handler fails first
  let secondManagerQueried = 0
  const m2 = createInferenceJobManager({
    storage,
    pollIntervalMs: 5,
    initialPollDelayMs: 50,
    fetchJobStatus: async (_projectId, jobId) => {
      secondManagerQueried += 1
      if (jobId === 'job-1') {
        return {
          project_id: 'proj-1',
          job_id: 'job-1',
          image_id: 'img-db-1',
          status: 'succeeded',
          attempts: 1,
          max_attempts: 3,
          artifacts: {
            original_url: '/api/v1/projects/proj-1/images/img-db-1/file',
            annotated_url: '/api/v1/projects/proj-1/images/img-db-1/annotated',
            overlay_url: null,
            analysis_url: '/api/v1/projects/proj-1/images/img-db-1/analysis',
          },
        }
      }
      throw new Error('Unexpected job poll')
    },
    onJobSucceeded: async () => {
      throw new Error('Temporary inspection list refresh failure')
    },
  })
  m2.setActiveProject('proj-1')
  await sleep(30)
  // Restored non-terminal job queried immediately even though initialPollDelayMs=50
  assert.equal(secondManagerQueried, 1)
  // Because onJobSucceeded failed, job stays in storage for safe retry/re-sync on next mount
  assert.equal(loadStoredJobsForProject('proj-1', storage).length, 1)
  m2.dispose()

  // Next mount succeeds completion handler -> storage cleaned up; failed job remains visible & unpolled
  let thirdManagerPolls = 0
  const m3 = createInferenceJobManager({
    storage,
    pollIntervalMs: 5,
    initialPollDelayMs: 50,
    fetchJobStatus: async (_projectId, jobId) => {
      thirdManagerPolls += 1
      if (jobId === 'job-1') {
        return {
          project_id: 'proj-1',
          job_id: 'job-1',
          image_id: 'img-db-1',
          status: 'succeeded',
          attempts: 1,
          max_attempts: 3,
          artifacts: {
            original_url: '/api/v1/projects/proj-1/images/img-db-1/file',
            annotated_url: null,
            overlay_url: null,
            analysis_url: '/api/v1/projects/proj-1/images/img-db-1/analysis',
          },
        }
      }
      return {
        project_id: 'proj-1',
        job_id: 'job-fail',
        image_id: 'img-fail',
        status: 'failed',
        attempts: 3,
        max_attempts: 3,
        error_code: 'OOM',
      }
    },
    onJobSucceeded: async () => {},
  })
  m3.setActiveProject('proj-1')
  await sleep(30)
  assert.equal(thirdManagerPolls, 1)
  assert.equal(loadStoredJobsForProject('proj-1', storage).length, 0)

  // Add a failed job and verify reload preserves failed state without polling
  m3.trackAcceptedUpload(makeUploadAccepted({ job_id: 'job-fail', image_id: 'img-fail' }))
  await sleep(80)
  assert.equal(m3.getJob('job-fail').status, JOB_STATUSES.FAILED)
  m3.dispose()

  let pollsAfterReload = 0
  const m4 = createInferenceJobManager({
    storage,
    pollIntervalMs: 5,
    fetchJobStatus: async () => {
      pollsAfterReload += 1
      return {}
    },
  })
  m4.setActiveProject('proj-1')
  await sleep(25)
  assert.equal(pollsAfterReload, 0)
  assert.equal(m4.getJob('job-fail').status, JOB_STATUSES.FAILED)
  assert.equal(m4.getJob('job-fail').error_code, 'OOM')
  assert.deepEqual(loadStoredJobsForProject('proj-other', storage), [])
  m4.dispose()
})

test('upload queue idempotency keys and zone filter reset logic behave safely', () => {
  const queue = createUploadQueueItems([
    { name: 'a.jpg', size: 100, lastModified: 1 },
    { name: 'b.jpg', size: 200, lastModified: 2 },
  ])
  assert.equal(queue.length, 2)
  assert.ok(queue[0].idempotencyKey)
  assert.ok(queue[1].idempotencyKey)
  assert.notEqual(queue[0].idempotencyKey, queue[1].idempotencyKey)

  const afterPartialFailure = reconcileUploadQueueAfterBatch(queue, [
    { ok: true, queueItemId: queue[0].id },
    { ok: false, queueItemId: queue[1].id },
  ])
  assert.equal(afterPartialFailure.length, 1)
  assert.equal(afterPartialFailure[0].file.name, 'b.jpg')
  // Failed item preserves exact same idempotencyKey for retry
  assert.equal(afterPartialFailure[0].idempotencyKey, queue[1].idempotencyKey)

  assert.equal(shouldResetZoneFilterForUpload({ zoneFilter: 'all', uploadedZoneId: null }), false)
  assert.equal(shouldResetZoneFilterForUpload({ zoneFilter: 'legacy', uploadedZoneId: 'z1' }), true)
  assert.equal(shouldResetZoneFilterForUpload({ zoneFilter: 'unassigned', uploadedZoneId: 'z1' }), true)
  assert.equal(shouldResetZoneFilterForUpload({ zoneFilter: 'unassigned', uploadedZoneId: null }), false)
  assert.equal(shouldResetZoneFilterForUpload({ zoneFilter: 'z1', uploadedZoneId: 'z2' }), true)
  assert.equal(shouldResetZoneFilterForUpload({ zoneFilter: 'z1', uploadedZoneId: 'z1' }), false)
})
