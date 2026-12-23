import { useMemo, useState } from 'react'
import { mergeProjectRecords } from '../lib/records.js'
import { MapPanel } from '../components/MapPanel.jsx'
import { IconMap, IconPin } from '../components/Icons.jsx'
import {
  Button,
  EmptyState,
  PageHeader,
  StatusIndicator,
} from '../components/ui.jsx'

export function SiteMapPage({
  user,
  projects,
  selectedProject,
  onSelectProject,
  images = [],
  inspections,
  initialSelectedId = null,
  onOpenInspection,
}) {
  const [selectedId, setSelectedId] = useState(initialSelectedId)
  const records = useMemo(
    () => mergeProjectRecords(inspections, images),
    [inspections, images],
  )
  const geotagged = records.filter(
    (item) => item.latitude != null && item.longitude != null,
  )
  const selected = geotagged.find((item) => item.id === selectedId) || null

  return (
    <div>
      <PageHeader
        eyebrow="Geospatial"
        title="Site Map"
        description="Explore EXIF GPS locations of uploaded site inspections on OpenStreetMap. Zone polygons and PostGIS boundaries are planned."
        actions={
          selectedProject && (
            <StatusIndicator tone="accent">
              {geotagged.length} geotagged {geotagged.length === 1 ? 'marker' : 'markers'}
            </StatusIndicator>
          )
        }
      />

      {!user ? (
        <EmptyState
          icon={<IconMap size={20} />}
          title="Sign in to view site locations"
          description="Authentication is required to access project inspection coordinates."
          action={
            <a className="btn btn-primary btn-md" href="/api/v1/auth/google/login">
              Sign in with Google
            </a>
          }
        />
      ) : !selectedProject ? (
        <EmptyState
          icon={<IconMap size={20} />}
          title="Select a project to view its map"
          description="Choose a project to display GPS-tagged inspection markers."
          action={
            projects.length > 0 && (
              <select
                className="select-inline"
                defaultValue=""
                onChange={(event) => event.target.value && onSelectProject(event.target.value)}
              >
                <option value="">Choose a project…</option>
                {projects.map((project) => (
                  <option key={project.id} value={project.id}>
                    {project.project_name}
                  </option>
                ))}
              </select>
            )
          }
        />
      ) : (
        <div className="map-page-layout">
          <aside className="surface surface-pad">
            <div className="surface-head">
              <div>
                <h3>Geotagged inspections</h3>
                <p>{selectedProject.project_name}</p>
              </div>
            </div>

            {geotagged.length === 0 ? (
              <EmptyState
                compact
                icon={<IconPin size={18} />}
                title="No GPS markers yet"
                description="Upload drone or mobile images containing EXIF GPS metadata to pin them on this map."
              />
            ) : (
              <div className="inspection-list">
                {geotagged.map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    className={`inspection-card ${selected?.id === item.id ? 'selected' : ''}`}
                    onClick={() => setSelectedId(item.id)}
                  >
                    <div className="inspection-card-copy">
                      <strong>{item.original_filename}</strong>
                      <div className="inspection-card-meta">
                        {item.recordType === 'legacy_image' ? (
                          <StatusIndicator tone="info">Previous upload</StatusIndicator>
                        ) : (
                          <StatusIndicator tone={item.zone_name ? 'accent' : 'neutral'}>
                            {item.zone_name || 'Unassigned'}
                          </StatusIndicator>
                        )}
                        <span className="mono">
                          {item.latitude.toFixed(4)}, {item.longitude.toFixed(4)}
                        </span>
                      </div>
                      <div style={{ marginTop: 6 }}>
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={(event) => {
                            event.stopPropagation()
                            onOpenInspection(item)
                          }}
                        >
                          Open inspection →
                        </Button>
                      </div>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </aside>

          <MapPanel
            items={geotagged}
            height={580}
            selectedId={selectedId}
            onSelectItem={(item) => setSelectedId(item.id)}
          />
        </div>
      )}
    </div>
  )
}
