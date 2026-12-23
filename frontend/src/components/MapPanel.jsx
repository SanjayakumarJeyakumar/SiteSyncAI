import { useEffect, useMemo, useState } from 'react'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'
import { IconPin } from './Icons.jsx'

export function MapPanel({
  items,
  height = 360,
  selectedId = null,
  onSelectItem = null,
  emptyMessage = 'No geotagged records yet. Images with embedded EXIF GPS coordinates appear here automatically.',
}) {
  const [container, setContainer] = useState(null)

  const geoItems = useMemo(
    () => items.filter((item) => item.latitude != null && item.longitude != null),
    [items],
  )

  useEffect(() => {
    if (!container) return undefined

    const map = L.map(container, { scrollWheelZoom: false })
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; OpenStreetMap contributors',
    }).addTo(map)

    if (geoItems.length > 0) {
      const markers = geoItems.map((item) => {
        const isSelected = selectedId != null && item.id === selectedId
        const marker = L.circleMarker([item.latitude, item.longitude], {
          radius: isSelected ? 9 : 7,
          color: '#ffffff',
          weight: 2,
          fillColor: isSelected ? '#15453b' : '#1d594c',
          fillOpacity: 0.92,
        })

        const popupEl = document.createElement('div')
        popupEl.className = 'map-popup'

        const title = document.createElement('strong')
        title.textContent = item.original_filename || item.label || 'Site record'
        popupEl.appendChild(title)

        const meta = document.createElement('div')
        meta.className = 'map-popup-meta'
        const parts = []
        if (item.zone_name) parts.push(item.zone_name)
        else if ('zone_name' in item) parts.push('Unassigned')
        if (item.inspected_at || item.created_at) {
          parts.push(new Date(item.inspected_at || item.created_at).toLocaleDateString())
        }
        meta.textContent = parts.join(' · ')
        popupEl.appendChild(meta)

        const coords = document.createElement('div')
        coords.className = 'map-popup-coords'
        coords.textContent = `${item.latitude.toFixed(5)}, ${item.longitude.toFixed(5)}`
        popupEl.appendChild(coords)

        marker.bindPopup(popupEl)
        if (onSelectItem) {
          marker.on('click', () => onSelectItem(item))
        }
        marker.addTo(map)
        if (isSelected) {
          marker.openPopup()
        }
        return marker
      })

      const group = L.featureGroup(markers)
      map.fitBounds(group.getBounds().pad(0.25), { maxZoom: 18 })
    } else {
      map.setView([20, 0], 2)
    }

    return () => {
      map.remove()
    }
  }, [container, geoItems, selectedId, onSelectItem])

  return (
    <div className="map-panel">
      <div
        className="map-canvas"
        style={{ height }}
        ref={setContainer}
      />
      {geoItems.length === 0 && (
        <div className="map-empty-bar">
          <IconPin size={14} />
          <span>{emptyMessage}</span>
        </div>
      )}
    </div>
  )
}
