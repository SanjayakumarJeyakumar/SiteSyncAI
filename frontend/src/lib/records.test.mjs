import assert from 'node:assert/strict'
import test from 'node:test'
import { countGeotaggedRecords, mergeProjectRecords } from './records.js'

test('includes legacy images without inspection rows and preserves GPS', () => {
  const images = [
    {
      id: 'img-legacy',
      original_filename: 'DJI_0016.jpg',
      file_size: 8362666,
      latitude: 34.0583,
      longitude: -117.1969,
      created_at: '2026-12-22T12:00:00Z',
    },
  ]

  const merged = mergeProjectRecords([], images)
  assert.equal(merged.length, 1)
  assert.equal(merged[0].recordType, 'legacy_image')
  assert.equal(merged[0].image_id, 'img-legacy')
  assert.equal(merged[0].original_filename, 'DJI_0016.jpg')
  assert.equal(merged[0].latitude, 34.0583)
  assert.equal(merged[0].longitude, -117.1969)
  assert.equal(merged[0].zone_id, null)
  assert.equal(countGeotaggedRecords(merged), 1)
})

test('does not duplicate images already linked to an inspection and sorts newest first', () => {
  const inspections = [
    {
      id: 'insp-1',
      image_id: 'img-linked',
      original_filename: 'new_site.jpg',
      file_size: 2048,
      latitude: null,
      longitude: null,
      inspected_at: '2026-12-23T08:00:00Z',
      zone_id: 'zone-a',
      zone_name: 'Zone A',
      notes: 'Pour check',
    },
  ]
  const images = [
    {
      id: 'img-linked',
      original_filename: 'new_site.jpg',
      file_size: 2048,
      latitude: null,
      longitude: null,
      created_at: '2026-12-23T08:00:00Z',
    },
    {
      id: 'img-old',
      original_filename: 'DJI_0136.jpg',
      file_size: 8629595,
      latitude: 34.0585,
      longitude: -117.1968,
      created_at: '2026-12-22T17:16:04Z',
    },
  ]

  const merged = mergeProjectRecords(inspections, images)
  assert.equal(merged.length, 2)
  assert.equal(merged[0].id, 'insp-1')
  assert.equal(merged[0].recordType, 'inspection')
  assert.equal(merged[1].image_id, 'img-old')
  assert.equal(merged[1].recordType, 'legacy_image')
  assert.equal(countGeotaggedRecords(merged), 1)
})
