const INTERNAL_SET_KEYS = new Set(['__quantity_types__'])

/**
 * Return `[setName, props]` entries safe for display in the BIM Inspector,
 * excluding internal backend metadata keys without mutating the source object.
 */
export function getVisibleSetEntries(sets) {
  if (!sets || typeof sets !== 'object' || Array.isArray(sets)) return []
  return Object.entries(sets).filter(([setName]) => !INTERNAL_SET_KEYS.has(setName))
}
