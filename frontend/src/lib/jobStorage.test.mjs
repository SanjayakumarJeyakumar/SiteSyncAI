import assert from 'node:assert/strict'
import test from 'node:test'
import {
  clearAllStoredJobs,
  clearStoredJobsForProject,
  INFERENCE_JOBS_STORAGE_KEY,
  loadStoredJobsForProject,
  removeStoredJob,
  upsertStoredJob,
} from './jobStorage.js'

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

test('jobStorage persists minimal job metadata, isolates by project, and strips sensitive fields', () => {
  const storage = createMemoryStorage()

  assert.equal(
    upsertStoredJob(
      {
        project_id: 'proj-a',
        job_id: 'job-1',
        image_id: 'img-1',
        inspection_id: 'insp-1',
        status: 'queued',
        original_filename: 'site_a.jpg',
        saved_filename: 'should-not-be-stored.jpg',
        access_token: 'secret-token',
        rawBytes: 'binary',
      },
      storage,
    ),
    true,
  )

  assert.equal(
    upsertStoredJob(
      {
        project_id: 'proj-b',
        job_id: 'job-2',
        image_id: 'img-2',
        inspection_id: 'insp-2',
        status: 'processing',
        original_filename: 'site_b.jpg',
      },
      storage,
    ),
    true,
  )

  const projAJobs = loadStoredJobsForProject('proj-a', storage)
  assert.equal(projAJobs.length, 1)
  assert.equal(projAJobs[0].job_id, 'job-1')
  assert.equal(projAJobs[0].status, 'queued')
  assert.equal('saved_filename' in projAJobs[0], false)
  assert.equal('access_token' in projAJobs[0], false)
  assert.equal('rawBytes' in projAJobs[0], false)

  const projBJobs = loadStoredJobsForProject('proj-b', storage)
  assert.equal(projBJobs.length, 1)
  assert.equal(projBJobs[0].job_id, 'job-2')

  removeStoredJob('proj-a', 'job-1', storage)
  assert.equal(loadStoredJobsForProject('proj-a', storage).length, 0)
  assert.equal(loadStoredJobsForProject('proj-b', storage).length, 1)

  clearStoredJobsForProject('proj-b', storage)
  assert.equal(loadStoredJobsForProject('proj-b', storage).length, 0)
  assert.equal(storage.getItem(INFERENCE_JOBS_STORAGE_KEY), null)
})

test('jobStorage handles corrupt data, unavailable storage, and logout clearing safely', () => {
  const corruptStorage = createMemoryStorage()
  corruptStorage.setItem(INFERENCE_JOBS_STORAGE_KEY, '{not-valid-json')
  assert.deepEqual(loadStoredJobsForProject('proj-a', corruptStorage), [])

  corruptStorage.setItem(
    INFERENCE_JOBS_STORAGE_KEY,
    JSON.stringify({
      version: 1,
      jobs: {
        bad1: null,
        bad2: { project_id: 'proj-a', status: 'invalid-status' },
        good: {
          project_id: 'proj-a',
          job_id: 'job-good',
          image_id: 'img-good',
          status: 'failed',
          error_code: 'WORKER_CRASHED',
        },
      },
    }),
  )
  const valid = loadStoredJobsForProject('proj-a', corruptStorage)
  assert.equal(valid.length, 1)
  assert.equal(valid[0].job_id, 'job-good')
  assert.equal(valid[0].status, 'failed')

  clearAllStoredJobs(corruptStorage)
  assert.deepEqual(loadStoredJobsForProject('proj-a', corruptStorage), [])

  // Unavailable or throwing storage never crashes
  assert.deepEqual(loadStoredJobsForProject('proj-a', null), [])
  assert.equal(upsertStoredJob({ project_id: 'p', job_id: 'j', image_id: 'i', status: 'queued' }, null), false)

  const throwingStorage = {
    getItem() {
      throw new Error('SecurityError')
    },
    setItem() {
      throw new Error('QuotaExceededError')
    },
    removeItem() {
      throw new Error('SecurityError')
    },
  }
  assert.deepEqual(loadStoredJobsForProject('proj-a', throwingStorage), [])
  assert.equal(upsertStoredJob({ project_id: 'p', job_id: 'j', image_id: 'i', status: 'queued' }, throwingStorage), false)
  assert.equal(clearAllStoredJobs(throwingStorage), false)
})
