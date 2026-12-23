import test from 'node:test'
import assert from 'node:assert/strict'
import {
  createProjectRequestController,
  runGuardedProjectRequest,
} from './projectRequests.js'

function createDeferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function makeAbortError() {
  const err = new Error('The operation was aborted.')
  err.name = 'AbortError'
  return err
}

for (const resource of ['images', 'zones', 'inspections']) {
  test(`${resource}: stale Project A response cannot overwrite Project B state`, async () => {
    const controller = createProjectRequestController()
    const state = { data: [], loading: false, error: '' }

    const deferredA = createDeferred()
    const deferredB = createDeferred()

    controller.setActiveProject('project-A')
    const pA = runGuardedProjectRequest({
      controller,
      resource,
      projectId: 'project-A',
      fetcher: () => deferredA.promise,
      onStart: () => {
        state.loading = true
        state.error = ''
      },
      onSuccess: (data) => {
        state.data = data
      },
      onError: (err) => {
        state.data = []
        state.error = err.message
      },
      onSettled: () => {
        state.loading = false
      },
    })

    // User switches to Project B before A finishes
    controller.setActiveProject('project-B')
    state.data = []
    state.error = ''
    const pB = runGuardedProjectRequest({
      controller,
      resource,
      projectId: 'project-B',
      fetcher: () => deferredB.promise,
      onStart: () => {
        state.loading = true
        state.error = ''
      },
      onSuccess: (data) => {
        state.data = data
      },
      onError: (err) => {
        state.data = []
        state.error = err.message
      },
      onSettled: () => {
        state.loading = false
      },
    })

    // Project B resolves first
    deferredB.resolve([{ id: `${resource}-B` }])
    const committedB = await pB
    assert.equal(committedB, true)
    assert.deepEqual(state.data, [{ id: `${resource}-B` }])
    assert.equal(state.loading, false)

    // Project A resolves later and MUST be ignored
    deferredA.resolve([{ id: `${resource}-A` }])
    const committedA = await pA
    assert.equal(committedA, false)
    assert.deepEqual(state.data, [{ id: `${resource}-B` }])
    assert.equal(state.loading, false)
    assert.equal(state.error, '')
  })
}

test('rapid A -> B -> C switching keeps only Project C data', async () => {
  const controller = createProjectRequestController()
  const state = { data: [], loading: false, error: '' }
  const dA = createDeferred()
  const dB = createDeferred()
  const dC = createDeferred()

  const start = (projectId, deferred) => {
    controller.setActiveProject(projectId)
    return runGuardedProjectRequest({
      controller,
      resource: 'inspections',
      projectId,
      fetcher: () => deferred.promise,
      onStart: () => { state.loading = true },
      onSuccess: (data) => { state.data = data },
      onError: (err) => { state.error = err.message },
      onSettled: () => { state.loading = false },
    })
  }

  const pA = start('A', dA)
  const pB = start('B', dB)
  const pC = start('C', dC)

  dC.resolve([{ id: 'C' }])
  assert.equal(await pC, true)
  assert.deepEqual(state.data, [{ id: 'C' }])
  assert.equal(state.loading, false)

  dA.resolve([{ id: 'A' }])
  assert.equal(await pA, false)
  dB.resolve([{ id: 'B' }])
  assert.equal(await pB, false)

  assert.deepEqual(state.data, [{ id: 'C' }])
  assert.equal(state.loading, false)
  assert.equal(state.error, '')
})

test('older request failure after newer success does not overwrite data or error', async () => {
  const controller = createProjectRequestController()
  const state = { data: [], loading: false, error: '' }
  const dA = createDeferred()
  const dB = createDeferred()

  controller.setActiveProject('A')
  const pA = runGuardedProjectRequest({
    controller,
    resource: 'zones',
    projectId: 'A',
    fetcher: () => dA.promise,
    onStart: () => { state.loading = true },
    onSuccess: (data) => { state.data = data },
    onError: (err) => {
      state.data = []
      state.error = err.message
    },
    onSettled: () => { state.loading = false },
  })

  controller.setActiveProject('B')
  const pB = runGuardedProjectRequest({
    controller,
    resource: 'zones',
    projectId: 'B',
    fetcher: () => dB.promise,
    onStart: () => { state.loading = true },
    onSuccess: (data) => { state.data = data },
    onError: (err) => {
      state.data = []
      state.error = err.message
    },
    onSettled: () => { state.loading = false },
  })

  dB.resolve([{ id: 'zone-B' }])
  await pB
  dA.reject(new Error('Project A failed'))
  await pA

  assert.deepEqual(state.data, [{ id: 'zone-B' }])
  assert.equal(state.error, '')
  assert.equal(state.loading, false)
})

test('older request receives AbortSignal abort and AbortError is ignored cleanly', async () => {
  const controller = createProjectRequestController()
  let signalA = null
  let errorCalled = false
  let loading = false
  const dB = createDeferred()

  controller.setActiveProject('A')
  const pA = runGuardedProjectRequest({
    controller,
    resource: 'images',
    projectId: 'A',
    fetcher: (signal) => {
      signalA = signal
      return new Promise((_, reject) => {
        signal.addEventListener('abort', () => reject(makeAbortError()))
      })
    },
    onStart: () => { loading = true },
    onSuccess: () => {},
    onError: () => { errorCalled = true },
    onSettled: () => { loading = false },
  })

  controller.setActiveProject('B')
  assert.equal(signalA.aborted, true)

  const pB = runGuardedProjectRequest({
    controller,
    resource: 'images',
    projectId: 'B',
    fetcher: () => dB.promise,
    onStart: () => { loading = true },
    onSuccess: () => {},
    onError: () => { errorCalled = true },
    onSettled: () => { loading = false },
  })

  await pA
  // A's abort must NOT clear B's active loading flag
  assert.equal(loading, true)
  assert.equal(errorCalled, false)

  dB.resolve([{ id: 'img-B' }])
  assert.equal(await pB, true)
  assert.equal(loading, false)
})

test('dispose on unmount aborts in-flight requests and prevents stale updates', async () => {
  const controller = createProjectRequestController()
  let signal = null
  let updated = false
  const deferred = createDeferred()

  controller.setActiveProject('A')
  const p = runGuardedProjectRequest({
    controller,
    resource: 'zones',
    projectId: 'A',
    fetcher: (s) => {
      signal = s
      return deferred.promise
    },
    onSuccess: () => { updated = true },
    onError: () => { updated = true },
    onSettled: () => { updated = true },
  })

  controller.dispose()
  assert.equal(signal.aborted, true)

  deferred.resolve([{ id: 'zone-A' }])
  assert.equal(await p, false)
  assert.equal(updated, false)
})

test('empty response from active project commits normally and clears previous data', async () => {
  const controller = createProjectRequestController()
  const state = { data: [{ id: 'stale' }], loading: false, error: '' }

  controller.setActiveProject('empty-project')
  const committed = await runGuardedProjectRequest({
    controller,
    resource: 'inspections',
    projectId: 'empty-project',
    fetcher: async () => [],
    onStart: () => { state.loading = true },
    onSuccess: (data) => { state.data = data },
    onError: (err) => { state.error = err.message },
    onSettled: () => { state.loading = false },
  })

  assert.equal(committed, true)
  assert.deepEqual(state.data, [])
  assert.equal(state.loading, false)
  assert.equal(state.error, '')
})

test('re-selecting the same project ignores an earlier generation response', async () => {
  const controller = createProjectRequestController()
  const state = { data: [] }
  const first = createDeferred()
  const second = createDeferred()

  controller.setActiveProject('A')
  const p1 = runGuardedProjectRequest({
    controller,
    resource: 'images',
    projectId: 'A',
    fetcher: () => first.promise,
    onSuccess: (data) => { state.data = data },
  })

  const p2 = runGuardedProjectRequest({
    controller,
    resource: 'images',
    projectId: 'A',
    fetcher: () => second.promise,
    onSuccess: (data) => { state.data = data },
  })

  second.resolve([{ id: 'fresh' }])
  assert.equal(await p2, true)
  first.resolve([{ id: 'stale' }])
  assert.equal(await p1, false)
  assert.deepEqual(state.data, [{ id: 'fresh' }])
})
