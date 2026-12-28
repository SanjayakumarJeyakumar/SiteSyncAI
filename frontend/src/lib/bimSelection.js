const DEFAULT_ELEMENT_PAGE_SIZE = 500
const MAX_ELEMENT_PAGES = 200

/**
 * Normalize and validate an element summary returned by the BIM elements API.
 */
function normalizeElementSummary(item, expectedVersionId) {
  if (!item || typeof item !== 'object') {
    throw new Error('Invalid BIM element item received from server.')
  }
  const rawGlobalId = item.global_id
  if (typeof rawGlobalId !== 'string' || !rawGlobalId.trim()) {
    throw new Error('BIM element is missing a valid global_id.')
  }
  if (typeof item.ifc_class !== 'string' || !item.ifc_class.trim()) {
    throw new Error(`BIM element ${rawGlobalId} is missing a valid ifc_class.`)
  }
  if (
    expectedVersionId &&
    item.bim_model_version_id != null &&
    item.bim_model_version_id !== expectedVersionId
  ) {
    throw new Error('Received BIM element belonging to a different model version.')
  }
  return item
}

/**
 * Build a Map<globalId, elementSummary> from an array of element summaries.
 */
export function buildGlobalIdIndex(elements, expectedVersionId = null) {
  if (!Array.isArray(elements)) {
    throw new Error('Expected BIM elements list to be an array.')
  }
  const index = new Map()
  for (const item of elements) {
    const normalized = normalizeElementSummary(item, expectedVersionId)
    const gid = normalized.global_id.trim()
    if (!index.has(gid)) {
      index.set(gid, normalized)
    }
  }
  return index
}

/**
 * Fetch all pages of BIM elements for a single version and return a GlobalId lookup map.
 */
export async function fetchAllBimElementsIndex(
  versionId,
  { fetchPage, pageSize = DEFAULT_ELEMENT_PAGE_SIZE, signal } = {},
) {
  if (!versionId) {
    return { index: new Map(), total: 0 }
  }
  if (typeof fetchPage !== 'function') {
    throw new Error('fetchPage function is required.')
  }
  const limit = Math.max(1, Math.min(Number(pageSize) || DEFAULT_ELEMENT_PAGE_SIZE, 500))
  const index = new Map()
  let offset = 0
  let total = null
  let pages = 0

  while (pages < MAX_ELEMENT_PAGES) {
    if (signal?.aborted) {
      const abortErr = new Error('The operation was aborted.')
      abortErr.name = 'AbortError'
      throw abortErr
    }

    const payload = await fetchPage({ limit, offset, signal })
    if (
      !payload ||
      typeof payload !== 'object' ||
      !Array.isArray(payload.items) ||
      typeof payload.total !== 'number' ||
      !Number.isFinite(payload.total) ||
      payload.total < 0
    ) {
      throw new Error('Unexpected BIM elements response format from server.')
    }

    total = payload.total
    const items = payload.items
    for (const rawItem of items) {
      const item = normalizeElementSummary(rawItem, versionId)
      const gid = item.global_id.trim()
      if (!index.has(gid)) {
        index.set(gid, item)
      }
    }

    pages += 1
    offset += items.length

    if (items.length === 0 || offset >= total || items.length < limit) {
      break
    }
  }

  return { index, total: total ?? index.size }
}

/**
 * Traverse an intersected Three.js object and its ancestors to find a valid
 * IFC GlobalId that exists in the current version's element index.
 */
export function resolveGlobalIdFromObject(object, globalIdIndex) {
  if (!object || !(globalIdIndex instanceof Map) || globalIdIndex.size === 0) {
    return null
  }

  let current = object
  const visited = new Set()

  while (current && !visited.has(current)) {
    visited.add(current)

    const candidates = []
    if (typeof current.userData?.globalId === 'string' && current.userData.globalId.trim()) {
      candidates.push(current.userData.globalId.trim())
    }
    if (typeof current.name === 'string' && current.name.trim()) {
      candidates.push(current.name.trim())
    }

    for (const candidate of candidates) {
      if (globalIdIndex.has(candidate)) {
        return {
          globalId: candidate,
          element: globalIdIndex.get(candidate),
          node: current,
        }
      }
    }

    current = current.parent || null
  }

  return null
}

/**
 * Collect all mesh objects belonging to a single IFC element subtree.
 * Stops descending into nested child nodes that represent a different indexed element.
 */
export function collectElementMeshes(rootNode, globalIdIndex = null, ownerGlobalId = null) {
  const meshes = []
  if (!rootNode) return meshes

  const visit = (node) => {
    if (!node) return
    if (
      node !== rootNode &&
      globalIdIndex instanceof Map &&
      typeof node.name === 'string' &&
      node.name.trim() &&
      node.name.trim() !== ownerGlobalId &&
      globalIdIndex.has(node.name.trim())
    ) {
      return
    }
    if (node.isMesh) {
      meshes.push(node)
    }
    if (Array.isArray(node.children)) {
      for (const child of node.children) {
        visit(child)
      }
    }
  }

  visit(rootNode)
  return meshes
}

/**
 * Manage highlight material application and restoration using a single reusable
 * highlight material without mutating shared original materials or leaking memory.
 */
export function createSelectionHighlighter(highlightMaterial) {
  const originalMaterials = new Map()

  function clear() {
    for (const [mesh, original] of originalMaterials.entries()) {
      mesh.material = original
    }
    originalMaterials.clear()
  }

  function highlight(meshes) {
    const nextList = Array.isArray(meshes) ? meshes : []
    const isSameSelection =
      nextList.length === originalMaterials.size &&
      nextList.every((mesh) => originalMaterials.has(mesh))
    if (isSameSelection) {
      return
    }

    clear()
    for (const mesh of nextList) {
      if (!mesh || !mesh.isMesh || originalMaterials.has(mesh)) continue
      const currentMaterial = mesh.material
      originalMaterials.set(mesh, currentMaterial)
      if (Array.isArray(currentMaterial)) {
        mesh.material = currentMaterial.map(() => highlightMaterial)
      } else {
        mesh.material = highlightMaterial
      }
    }
  }

  function getHighlightedMeshes() {
    return Array.from(originalMaterials.keys())
  }

  return {
    highlight,
    clear,
    getHighlightedMeshes,
  }
}

/**
 * Collect sorted unique IFC class names present in the element index.
 */
export function collectIfcClasses(globalIdIndex) {
  if (!(globalIdIndex instanceof Map)) return []
  const classes = new Set()
  for (const el of globalIdIndex.values()) {
    if (typeof el?.ifc_class === 'string' && el.ifc_class.trim()) {
      classes.add(el.ifc_class.trim())
    }
  }
  return Array.from(classes).sort((a, b) => a.localeCompare(b))
}

/**
 * Filter element summaries by storeyId, ifcClass, and case-insensitive text query
 * matching name, global_id, or tag.
 */
export function filterElementIndex(
  globalIdIndex,
  { storeyId = '', ifcClass = '', query = '' } = {},
) {
  if (!(globalIdIndex instanceof Map)) return []
  const q = typeof query === 'string' ? query.trim().toLowerCase() : ''
  const result = []

  for (const el of globalIdIndex.values()) {
    if (storeyId && el.storey_id !== storeyId) continue
    if (ifcClass && el.ifc_class !== ifcClass) continue
    if (q) {
      const nameMatch = typeof el.name === 'string' && el.name.toLowerCase().includes(q)
      const gidMatch = typeof el.global_id === 'string' && el.global_id.toLowerCase().includes(q)
      const tagMatch = typeof el.tag === 'string' && el.tag.toLowerCase().includes(q)
      if (!nameMatch && !gidMatch && !tagMatch) continue
    }
    result.push(el)
  }

  result.sort((a, b) => {
    const classCmp = String(a.ifc_class || '').localeCompare(String(b.ifc_class || ''))
    if (classCmp !== 0) return classCmp
    return String(a.global_id || '').localeCompare(String(b.global_id || ''))
  })
  return result
}

/**
 * Track original node.visible flags and apply a Set<globalId> hidden filter
 * without permanently mutating or removing scene objects.
 */
export function createVisibilityController() {
  const originalVisibility = new Map()

  function restoreAll() {
    for (const [node, wasVisible] of originalVisibility.entries()) {
      node.visible = wasVisible
    }
    originalVisibility.clear()
  }

  function apply(nodesByGlobalId, hiddenGlobalIds) {
    restoreAll()
    if (!(nodesByGlobalId instanceof Map) || !(hiddenGlobalIds instanceof Set) || hiddenGlobalIds.size === 0) {
      return
    }
    for (const gid of hiddenGlobalIds) {
      const nodes = nodesByGlobalId.get(gid)
      if (!Array.isArray(nodes)) continue
      for (const node of nodes) {
        if (!originalVisibility.has(node)) {
          originalVisibility.set(node, node.visible !== false)
        }
        node.visible = false
      }
    }
  }

  return { apply, restoreAll }
}
