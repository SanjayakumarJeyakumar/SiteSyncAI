/**
 * Combine inspection records with any legacy project_files rows that were
 * uploaded before the `inspections` table existed. Never mutates inputs or
 * invents fake inspection IDs.
 */
export function mergeProjectRecords(inspections = [], images = []) {
  const safeInspections = Array.isArray(inspections) ? inspections : []
  const safeImages = Array.isArray(images) ? images : []

  const linkedImageIds = new Set()
  const merged = safeInspections.map((item) => {
    linkedImageIds.add(item.image_id)
    return {
      ...item,
      recordType: 'inspection',
    }
  })

  for (const image of safeImages) {
    if (!image || linkedImageIds.has(image.id)) continue
    merged.push({
      id: `image:${image.id}`,
      image_id: image.id,
      recordType: 'legacy_image',
      original_filename: image.original_filename,
      file_size: image.file_size,
      latitude: image.latitude ?? null,
      longitude: image.longitude ?? null,
      inspected_at: image.created_at,
      created_at: image.created_at,
      zone_id: null,
      zone_name: null,
      notes: null,
    })
  }

  return merged.sort((a, b) => {
    const timeA = new Date(a.inspected_at || a.created_at || 0).getTime()
    const timeB = new Date(b.inspected_at || b.created_at || 0).getTime()
    return timeB - timeA
  })
}

export function countGeotaggedRecords(records = []) {
  return records.filter(
    (item) => item.latitude != null && item.longitude != null,
  ).length
}
