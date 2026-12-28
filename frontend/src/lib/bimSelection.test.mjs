import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildGlobalIdIndex,
  collectElementMeshes,
  collectIfcClasses,
  createSelectionHighlighter,
  createVisibilityController,
  fetchAllBimElementsIndex,
  filterElementIndex,
  resolveGlobalIdFromObject,
} from './bimSelection.js'
import { getBimElementDetail } from './bimApi.js'

test('buildGlobalIdIndex maps valid elements and rejects cross-version items', () => {
  const index = buildGlobalIdIndex(
    [
      {
        id: 'el-1',
        bim_model_version_id: 'ver-1',
        global_id: '1AQAupaRP1txwK1AGiN61V',
        ifc_class: 'IfcWall',
        name: 'Outer Wall',
        has_geometry: true,
      },
    ],
    'ver-1',
  )
  assert.equal(index.size, 1)
  assert.equal(index.get('1AQAupaRP1txwK1AGiN61V').ifc_class, 'IfcWall')

  assert.throws(() =>
    buildGlobalIdIndex(
      [
        {
          id: 'el-2',
          bim_model_version_id: 'ver-2',
          global_id: 'WRONG_VER_GID',
          ifc_class: 'IfcSlab',
        },
      ],
      'ver-1',
    ),
  )

  assert.throws(() => buildGlobalIdIndex([{ global_id: '   ', ifc_class: 'IfcWall' }]))
})

test('fetchAllBimElementsIndex paginates through all pages and validates response shape', async () => {
  const pages = [
    {
      total: 3,
      limit: 2,
      offset: 0,
      items: [
        { bim_model_version_id: 'v1', global_id: 'G1', ifc_class: 'IfcWall', name: 'W1' },
        { bim_model_version_id: 'v1', global_id: 'G2', ifc_class: 'IfcWall', name: 'W2' },
      ],
    },
    {
      total: 3,
      limit: 2,
      offset: 2,
      items: [
        { bim_model_version_id: 'v1', global_id: 'G3', ifc_class: 'IfcSlab', name: 'S1' },
      ],
    },
  ]
  const calls = []
  const { index, total } = await fetchAllBimElementsIndex('v1', {
    pageSize: 2,
    fetchPage: async ({ limit, offset }) => {
      calls.push({ limit, offset })
      return pages.shift()
    },
  })

  assert.deepEqual(calls, [
    { limit: 2, offset: 0 },
    { limit: 2, offset: 2 },
  ])
  assert.equal(total, 3)
  assert.equal(index.size, 3)
  assert.equal(index.get('G3').ifc_class, 'IfcSlab')

  // Reject malformed payload
  await assert.rejects(() =>
    fetchAllBimElementsIndex('v1', {
      fetchPage: async () => ({ items: 'not-an-array', total: 1 }),
    }),
  )

  // Respect aborted signal
  const controller = new AbortController()
  controller.abort()
  await assert.rejects(
    () =>
      fetchAllBimElementsIndex('v1', {
        signal: controller.signal,
        fetchPage: async () => ({ items: [], total: 0 }),
      }),
    (err) => err.name === 'AbortError',
  )
})

test('resolveGlobalIdFromObject traverses parents and rejects unindexed nodes', () => {
  const index = buildGlobalIdIndex([
    { bim_model_version_id: 'v1', global_id: 'WALL_GID_1', ifc_class: 'IfcWall', name: 'Wall 1' },
  ])

  const wallNode = { name: 'WALL_GID_1', parent: null }
  const childMesh = { name: 'primitive_0', parent: wallNode, isMesh: true }
  const hit = resolveGlobalIdFromObject(childMesh, index)
  assert.equal(hit.globalId, 'WALL_GID_1')
  assert.equal(hit.element.ifc_class, 'IfcWall')
  assert.equal(hit.node, wallNode)

  // Arbitrary / unindexed object names must NOT resolve as IFC GlobalIds.
  const gridObj = { name: 'GridHelper', parent: null }
  assert.equal(resolveGlobalIdFromObject(gridObj, index), null)

  // Empty node names and null hits return null.
  const emptyMesh = { name: '', parent: null, isMesh: true }
  assert.equal(resolveGlobalIdFromObject(emptyMesh, index), null)
  assert.equal(resolveGlobalIdFromObject(null, index), null)
})

test('collectElementMeshes gathers multi-child meshes and stops at nested distinct elements', () => {
  const index = buildGlobalIdIndex([
    { bim_model_version_id: 'v1', global_id: 'PARENT_GID', ifc_class: 'IfcWall' },
    { bim_model_version_id: 'v1', global_id: 'CHILD_DOOR_GID', ifc_class: 'IfcDoor' },
  ])

  const childMeshA = { name: 'part_a', isMesh: true, children: [] }
  const childMeshB = { name: 'part_b', isMesh: true, children: [] }
  const nestedDoorMesh = { name: 'door_prim', isMesh: true, children: [] }
  const nestedDoor = { name: 'CHILD_DOOR_GID', isMesh: false, children: [nestedDoorMesh] }
  const parentWall = { name: 'PARENT_GID', isMesh: false, children: [childMeshA, childMeshB, nestedDoor] }

  const meshes = collectElementMeshes(parentWall, index, 'PARENT_GID')
  assert.deepEqual(meshes, [childMeshA, childMeshB])
})

test('createSelectionHighlighter handles single/multi-material meshes and restores originals safely', () => {
  const sharedMat = { id: 'shared-original' }
  const matA = { id: 'mat-a' }
  const matB = { id: 'mat-b' }
  const highlightMat = { id: 'highlight-reusable' }

  const mesh1 = { isMesh: true, material: sharedMat }
  const mesh2 = { isMesh: true, material: [matA, matB] }
  const mesh3 = { isMesh: true, material: sharedMat }

  const highlighter = createSelectionHighlighter(highlightMat)

  // Select single + multi-material element meshes together.
  highlighter.highlight([mesh1, mesh2])
  assert.equal(mesh1.material, highlightMat)
  assert.deepEqual(mesh2.material, [highlightMat, highlightMat])
  // Shared material on unselected mesh3 remains completely untouched.
  assert.equal(mesh3.material, sharedMat)
  assert.equal(sharedMat.id, 'shared-original')

  // Clicking same selection again keeps state cleanly without swapping originals.
  highlighter.highlight([mesh1, mesh2])
  assert.equal(mesh1.material, highlightMat)

  // Switching selection restores mesh1 and mesh2 to exact original references.
  highlighter.highlight([mesh3])
  assert.equal(mesh1.material, sharedMat)
  assert.deepEqual(mesh2.material, [matA, matB])
  assert.equal(mesh3.material, highlightMat)

  // Clearing selection restores mesh3.
  highlighter.clear()
  assert.equal(mesh3.material, sharedMat)
  assert.deepEqual(highlighter.getHighlightedMeshes(), [])
})

test('collectIfcClasses and filterElementIndex compose storey, class, and query filters', () => {
  const index = buildGlobalIdIndex([
    { bim_model_version_id: 'v1', storey_id: 's1', global_id: 'WALL_1', ifc_class: 'IfcWall', name: 'Outer Wall', tag: 'T-101' },
    { bim_model_version_id: 'v1', storey_id: 's2', global_id: 'WALL_2', ifc_class: 'IfcWall', name: 'Inner Wall', tag: 'T-102' },
    { bim_model_version_id: 'v1', storey_id: 's1', global_id: 'SLAB_1', ifc_class: 'IfcSlab', name: 'Ground Slab', tag: 'S-201' },
  ])

  assert.deepEqual(collectIfcClasses(index), ['IfcSlab', 'IfcWall'])
  assert.deepEqual(filterElementIndex(index, { storeyId: 's1' }).map((e) => e.global_id), ['SLAB_1', 'WALL_1'])
  assert.deepEqual(filterElementIndex(index, { ifcClass: 'IfcWall' }).map((e) => e.global_id), ['WALL_1', 'WALL_2'])
  assert.deepEqual(filterElementIndex(index, { query: 'outer' }).map((e) => e.global_id), ['WALL_1'])
  assert.deepEqual(filterElementIndex(index, { query: 'wall_2' }).map((e) => e.global_id), ['WALL_2'])
  assert.deepEqual(filterElementIndex(index, { query: 's-201' }).map((e) => e.global_id), ['SLAB_1'])
  assert.deepEqual(
    filterElementIndex(index, { storeyId: 's1', ifcClass: 'IfcWall', query: 't-101' }).map((e) => e.global_id),
    ['WALL_1'],
  )
})

test('createVisibilityController hides nodes and restores original visibility flags', () => {
  const wallNode = { name: 'W1', visible: true }
  const hiddenByAuthor = { name: 'W2', visible: false }
  const nodesByGlobalId = new Map([
    ['W1', [wallNode]],
    ['W2', [hiddenByAuthor]],
  ])

  const ctrl = createVisibilityController()
  ctrl.apply(nodesByGlobalId, new Set(['W1', 'W2']))
  assert.equal(wallNode.visible, false)
  assert.equal(hiddenByAuthor.visible, false)

  // Restore reverts W1 to true while preserving W2's original false.
  ctrl.restoreAll()
  assert.equal(wallNode.visible, true)
  assert.equal(hiddenByAuthor.visible, false)
})

test('getBimElementDetail encodes GlobalId and includes credentials', async () => {
  const originalFetch = globalThis.fetch
  let captured = null
  globalThis.fetch = async (url, options) => {
    captured = { url, options }
    return { ok: true, status: 200, json: async () => ({ global_id: '3wdauVJT5Fx9drrREiDqA$' }) }
  }
  try {
    const controller = new AbortController()
    await getBimElementDetail('ver-1', '3wdauVJT5Fx9drrREiDqA$', { signal: controller.signal })
    assert.equal(captured.url, '/api/v1/bim/versions/ver-1/elements/3wdauVJT5Fx9drrREiDqA%24')
    assert.equal(captured.options.credentials, 'include')
    assert.equal(captured.options.signal, controller.signal)
  } finally {
    globalThis.fetch = originalFetch
  }
})
