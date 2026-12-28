import assert from 'node:assert/strict'
import test from 'node:test'
import {
  createBimJobPoller,
  deriveModelNameFromFilename,
  formatFileSize,
  validateIfcFile,
} from './bimUpload.js'
import { uploadBimModel } from './bimApi.js'

test('validateIfcFile enforces .ifc extension, non-empty size, and max limit', () => {
  assert.equal(validateIfcFile({ name: 'Building-Architecture.ifc', size: 142325 }).valid, true)
  assert.equal(validateIfcFile({ name: 'model.IFCZIP', size: 100 }).valid, false)
  assert.equal(validateIfcFile({ name: 'model.rvt', size: 100 }).valid, false)
  assert.equal(validateIfcFile({ name: 'empty.ifc', size: 0 }).valid, false)
  assert.equal(
    validateIfcFile({ name: 'big.ifc', size: 500 }, { maxSizeBytes: 100 }).valid,
    false,
  )
  assert.equal(deriveModelNameFromFilename('Building-Architecture.ifc'), 'Building-Architecture')
  assert.equal(formatFileSize(1536), '1.5 KB')
})

test('uploadBimModel sends FormData with credentials include and no manual Content-Type', async () => {
  const originalFetch = globalThis.fetch
  let captured = null
  globalThis.fetch = async (url, options) => {
    captured = { url, options }
    return {
      ok: true,
      status: 202,
      json: async () => ({
        model_id: 'm1',
        version_id: 'v1',
        job_id: 'j1',
        version_number: 1,
        sha256: 'a'.repeat(64),
        status: 'queued',
      }),
    }
  }
  try {
    const file = new Blob(['ISO-10303-21;'], { type: 'application/octet-stream' })
    const res = await uploadBimModel('proj-1', { file, name: 'Test Model' })
    assert.equal(res.status, 'queued')
    assert.equal(captured.url, '/api/v1/projects/proj-1/bim/models')
    assert.equal(captured.options.method, 'POST')
    assert.equal(captured.options.credentials, 'include')
    assert.ok(captured.options.body instanceof FormData)
    assert.equal(captured.options.body.get('name'), 'Test Model')
    assert.equal(captured.options.headers, undefined)
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('createBimJobPoller stops on succeeded and cleans up on dispose', async () => {
  const sequence = [
    { id: 'j1', status: 'queued' },
    { id: 'j1', status: 'processing' },
    { id: 'j1', status: 'succeeded', bim_model_version_id: 'v1' },
  ]
  const seen = []
  let completed = null

  const poller = createBimJobPoller({
    jobId: 'j1',
    intervalMs: 10,
    fetchJob: async () => sequence.shift(),
    onUpdate: (job) => seen.push(job.status),
    onComplete: (job) => {
      completed = job.status
    },
  })

  await new Promise((resolve) => setTimeout(resolve, 80))
  poller.dispose()

  assert.deepEqual(seen, ['queued', 'processing', 'succeeded'])
  assert.equal(completed, 'succeeded')
})
