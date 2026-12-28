import assert from 'node:assert/strict'
import test from 'node:test'
import { getVisibleSetEntries } from './bimInspector.js'

test('hides __quantity_types__ while keeping Qto_WallBaseQuantities intact and unmutated', () => {
  const quantities = {
    Qto_WallBaseQuantities: { Length: 6000, NetSideArea: 21.154416, NetVolume: 4.230883 },
    __quantity_types__: {
      Qto_WallBaseQuantities: {
        Length: { ifc_type: 'IfcQuantityLength', unit: null },
      },
    },
  }

  const visible = getVisibleSetEntries(quantities)
  assert.deepEqual(
    visible.map(([k]) => k),
    ['Qto_WallBaseQuantities'],
  )
  assert.equal(Object.hasOwn(quantities, '__quantity_types__'), true)
})

test('preserves ordinary property sets', () => {
  const psets = {
    Pset_WallCommon: { IsExternal: true, LoadBearing: true },
    Custom_Set: { Notes: 'ok' },
  }
  const visible = getVisibleSetEntries(psets)
  assert.deepEqual(
    visible.map(([k]) => k),
    ['Pset_WallCommon', 'Custom_Set'],
  )
})

test('handles null, undefined, and malformed inputs safely', () => {
  assert.deepEqual(getVisibleSetEntries(null), [])
  assert.deepEqual(getVisibleSetEntries(undefined), [])
  assert.deepEqual(getVisibleSetEntries('bad'), [])
  assert.deepEqual(getVisibleSetEntries(42), [])
  assert.deepEqual(getVisibleSetEntries([]), [])
})
