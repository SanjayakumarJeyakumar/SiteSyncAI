import { useMemo, useState } from 'react'
import { countGeotaggedRecords, mergeProjectRecords } from '../lib/records.js'
import { MapPanel } from '../components/MapPanel.jsx'
import { InspectionsWorkspace } from './InspectionsPage.jsx'
import { BimViewerPage } from './BimViewerPage.jsx'
import { DocumentsPage } from './DocumentsPage.jsx'
import {
  IconArrowLeft,
  IconEdit,
  IconLayers,
  IconPin,
  IconPlus,
  IconScan,
  IconTrash,
  IconUpload,
} from '../components/Icons.jsx'
import {
  Button,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  LoadingState,
  Modal,
  PageHeader,
  StatCard,
  StatusIndicator,
} from '../components/ui.jsx'

function ZoneModal({ title, subtitle, initialValues, submitLabel, onClose, onSubmit }) {
  const [name, setName] = useState(initialValues?.name || '')
  const [description, setDescription] = useState(initialValues?.description || '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function handleSubmit(event) {
    event.preventDefault()
    setError('')
    const trimmed = name.trim()
    if (!trimmed) {
      setError('Zone name is required.')
      return
    }
    setBusy(true)
    try {
      await onSubmit({
        name: trimmed,
        description: description.trim() || null,
      })
      onClose()
    } catch (err) {
      setError(err.message || 'Could not save construction zone.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal title={title} subtitle={subtitle} onClose={onClose} maxWidth={480}>
      <form className="form-stack" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="zone-name-input">Zone name</label>
          <input
            id="zone-name-input"
            required
            maxLength={255}
            placeholder="e.g., Zone A — Foundation"
            value={name}
            onChange={(event) => setName(event.target.value)}
            disabled={busy}
          />
        </div>
        <div className="field">
          <label htmlFor="zone-desc-input">Description (optional)</label>
          <textarea
            id="zone-desc-input"
            placeholder="Describe the physical area covered by this zone…"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            disabled={busy}
          />
        </div>
        {error && <ErrorState message={error} />}
        <div className="modal-actions">
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="submit" variant="primary" disabled={busy}>
            {busy ? 'Saving…' : submitLabel}
          </Button>
        </div>
      </form>
    </Modal>
  )
}

export function ProjectWorkspace({
  project,
  user,
  images,
  zones,
  zonesLoading,
  zonesError,
  inspections,
  inspectionsLoading,
  inspectionsError,
  onRetryZones,
  onRetryInspections,
  onCreateZone,
  onUpdateZone,
  onDeleteZone,
  onRefreshContext,
  onNotice,
  onBack,
}) {
  const [tab, setTab] = useState('overview')
  const [zoneFilterSeed, setZoneFilterSeed] = useState('')
  const [inspectionSeed, setInspectionSeed] = useState(null)
  const [uploadSeed, setUploadSeed] = useState(false)
  const [createZoneOpen, setCreateZoneOpen] = useState(false)
  const [editingZone, setEditingZone] = useState(null)
  const [deletingZone, setDeletingZone] = useState(null)
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [deleteError, setDeleteError] = useState('')

  const records = useMemo(
    () => mergeProjectRecords(inspections, images),
    [inspections, images],
  )
  const geotaggedCount = useMemo(
    () => countGeotaggedRecords(records),
    [records],
  )

  async function confirmDeleteZone() {
    if (!deletingZone) return
    setDeleteBusy(true)
    setDeleteError('')
    try {
      await onDeleteZone(deletingZone.id)
      setDeletingZone(null)
    } catch (err) {
      setDeleteError(err.message || 'Could not delete construction zone.')
    } finally {
      setDeleteBusy(false)
    }
  }

  return (
    <div>
      <button type="button" className="back-link" onClick={onBack}>
        <IconArrowLeft size={14} />
        All projects
      </button>

      <PageHeader
        eyebrow="Project Workspace"
        title={project.project_name}
        description={project.location ? `${project.location}${project.description ? ` · ${project.description}` : ''}` : project.description || 'Construction monitoring workspace'}
        actions={
          <Button
            variant="primary"
            onClick={() => {
              setZoneFilterSeed('')
              setInspectionSeed(null)
              setUploadSeed(true)
              setTab('inspections')
            }}
          >
            <IconUpload size={15} />
            Upload site image
          </Button>
        }
      />

      <nav className="tabs" aria-label="Project sections">
        <button type="button" className={`tab-btn ${tab === 'overview' ? 'active' : ''}`} onClick={() => setTab('overview')}>
          Overview
        </button>
        <button type="button" className={`tab-btn ${tab === 'inspections' ? 'active' : ''}`} onClick={() => setTab('inspections')}>
          AI Inspections <span className="tab-count tabular">{records.length}</span>
        </button>
        <button type="button" className={`tab-btn ${tab === 'map' ? 'active' : ''}`} onClick={() => setTab('map')}>
          Site Map <span className="tab-count tabular">{geotaggedCount}</span>
        </button>
        <button type="button" className={`tab-btn ${tab === 'zones' ? 'active' : ''}`} onClick={() => setTab('zones')}>
          Construction Zones <span className="tab-count tabular">{zones.length}</span>
        </button>
        <button type="button" className={`tab-btn ${tab === 'bim' ? 'active' : ''}`} onClick={() => setTab('bim')}>
          BIM Viewer
        </button>
        <button type="button" className={`tab-btn ${tab === 'progress' ? 'active' : ''}`} onClick={() => setTab('progress')}>
          Progress <span className="nav-planned-tag">Plan</span>
        </button>
        <button type="button" className={`tab-btn ${tab === 'documents' ? 'active' : ''}`} onClick={() => setTab('documents')}>
          Documents
        </button>
        <button type="button" className={`tab-btn ${tab === 'team' ? 'active' : ''}`} onClick={() => setTab('team')}>
          Team <span className="nav-planned-tag">Plan</span>
        </button>
      </nav>

      {tab === 'overview' && (
        <>
          <div className="stats-row">
            <StatCard
              label="Inspections"
              value={inspections.length}
              meta="Linked to project site images"
              icon={<IconScan size={15} />}
              tone="accent"
            />
            <StatCard
              label="Stored site images"
              value={images.length}
              meta="JPEG, PNG, or WEBP uploads"
              icon={<IconUpload size={15} />}
            />
            <StatCard
              label="Construction zones"
              value={zones.length}
              meta="Unique names per project"
              icon={<IconLayers size={15} />}
            />
            <StatCard
              label="Geotagged markers"
              value={geotaggedCount}
              meta="From embedded EXIF GPS"
              icon={<IconPin size={15} />}
            />
          </div>

          <div className="grid-workspace">
            <section className="surface surface-pad">
              <div className="surface-head">
                <div>
                  <h2>Site map</h2>
                  <p>EXIF GPS locations for this project’s inspections.</p>
                </div>
                <Button variant="ghost" size="sm" onClick={() => setTab('map')}>
                  Expand map
                </Button>
              </div>
              <MapPanel
                items={records}
                height={310}
                onSelectItem={(item) => {
                  setInspectionSeed(item.id)
                  setZoneFilterSeed('')
                  setUploadSeed(false)
                  setTab('inspections')
                }}
              />
            </section>

            <section className="surface surface-pad">
              <div className="surface-head">
                <div>
                  <h2>Recent images & inspections</h2>
                  <p>Click a record to open AI details.</p>
                </div>
                <Button variant="ghost" size="sm" onClick={() => setTab('inspections')}>
                  View all
                </Button>
              </div>

              {records.length === 0 ? (
                <EmptyState
                  compact
                  icon={<IconScan size={18} />}
                  title="No images or inspections yet"
                  description="Upload a construction photograph to create your first inspection."
                  action={
                    <Button
                      variant="primary"
                      size="sm"
                      onClick={() => {
                        setUploadSeed(true)
                        setTab('inspections')
                      }}
                    >
                      Upload image
                    </Button>
                  }
                />
              ) : (
                <div className="feed-list">
                  {records.slice(0, 6).map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      className="feed-row feed-row-clickable"
                      onClick={() => {
                        setInspectionSeed(item.id)
                        setZoneFilterSeed('')
                        setUploadSeed(false)
                        setTab('inspections')
                      }}
                    >
                      <div className="feed-row-main">
                        <strong>{item.original_filename}</strong>
                        <span>{new Date(item.inspected_at).toLocaleString()}</span>
                      </div>
                      {item.recordType === 'legacy_image' ? (
                        <StatusIndicator tone="info">Previous upload</StatusIndicator>
                      ) : (
                        <StatusIndicator tone={item.zone_name ? 'accent' : 'neutral'}>
                          {item.zone_name || 'Unassigned'}
                        </StatusIndicator>
                      )}
                    </button>
                  ))}
                </div>
              )}
            </section>
          </div>
        </>
      )}

      {tab === 'inspections' && (
        <InspectionsWorkspace
          key={`${project.id}-${zoneFilterSeed || 'all'}-${inspectionSeed || 'none'}-${uploadSeed ? 'up' : 'view'}`}
          projectId={project.id}
          zones={zones}
          zonesError={zonesError}
          images={images}
          inspections={inspections}
          inspectionsLoading={inspectionsLoading}
          inspectionsError={inspectionsError}
          initialZoneId={zoneFilterSeed}
          initialInspectionId={inspectionSeed}
          showUploadDefault={uploadSeed}
          onRetryInspections={onRetryInspections}
          onUploadComplete={onRefreshContext}
          onShowOnMap={(item) => {
            setInspectionSeed(item.id)
            setTab('map')
          }}
        />
      )}

      {tab === 'map' && (
        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <h2>Project site map</h2>
              <p>Inspect EXIF GPS locations captured in uploaded photographs. PostGIS zone polygons are planned.</p>
            </div>
            <StatusIndicator tone="accent">
              {geotaggedCount} geotagged
            </StatusIndicator>
          </div>
          <MapPanel
            items={records}
            height={520}
            selectedId={inspectionSeed}
            onSelectItem={(item) => {
              setInspectionSeed(item.id)
              setZoneFilterSeed('')
              setUploadSeed(false)
              setTab('inspections')
            }}
          />
        </section>
      )}

      {tab === 'zones' && (
        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <h2>Construction zones</h2>
              <p>Creating, renaming, or deleting zones requires owner or admin permissions.</p>
            </div>
            <Button variant="primary" size="sm" onClick={() => setCreateZoneOpen(true)}>
              <IconPlus size={14} />
              Add zone
            </Button>
          </div>

          {zonesLoading ? (
            <LoadingState label="Loading construction zones…" />
          ) : zonesError ? (
            <ErrorState message={zonesError} onRetry={onRetryZones} />
          ) : zones.length === 0 ? (
            <EmptyState
              icon={<IconLayers size={20} />}
              title="No construction zones yet"
              description="Define physical zones (e.g., Zone A — Foundation) to organize inspections."
              action={
                <Button variant="primary" size="sm" onClick={() => setCreateZoneOpen(true)}>
                  <IconPlus size={14} />
                  Create first zone
                </Button>
              }
            />
          ) : (
            <div className="zone-list">
              {zones.map((zone) => {
                const count = inspections.filter((item) => item.zone_id === zone.id).length
                return (
                  <article className="zone-item" key={zone.id}>
                    <div className="zone-item-main">
                      <strong>{zone.name}</strong>
                      <p>{zone.description || 'No description added.'}</p>
                      <small>
                        {count} {count === 1 ? 'inspection' : 'inspections'} · Created {new Date(zone.created_at).toLocaleDateString()}
                      </small>
                    </div>
                    <div className="zone-item-actions">
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => {
                          setZoneFilterSeed(zone.id)
                          setInspectionSeed(null)
                          setTab('inspections')
                        }}
                      >
                        View inspections
                      </Button>
                      <button
                        type="button"
                        className="icon-button"
                        aria-label={`Edit ${zone.name}`}
                        title="Edit zone"
                        onClick={() => setEditingZone(zone)}
                      >
                        <IconEdit size={14} />
                      </button>
                      <button
                        type="button"
                        className="icon-button"
                        aria-label={`Delete ${zone.name}`}
                        title="Delete zone"
                        onClick={() => {
                          setDeleteError('')
                          setDeletingZone(zone)
                        }}
                      >
                        <IconTrash size={14} />
                      </button>
                    </div>
                  </article>
                )
              })}
            </div>
          )}
        </section>
      )}

      {tab === 'bim' && <BimViewerPage projectId={project.id} />}

      {tab === 'progress' && (
        <EmptyState
          title="Progress tracking is planned"
          description="Work packages, planned quantities, weights, and AI-estimated progress rollups have not been implemented yet. No placeholder percentages are shown."
        />
      )}

      {tab === 'documents' && (
        <DocumentsPage project={project} user={user} onNotice={onNotice} />
      )}

      {tab === 'team' && (
        <EmptyState
          title="Team invitations are planned"
          description="Database models for members and invitations exist, but invitation API routes and UI are not yet implemented."
        />
      )}

      {createZoneOpen && (
        <ZoneModal
          title="Create construction zone"
          subtitle="Requires owner or admin permission."
          submitLabel="Create zone"
          onClose={() => setCreateZoneOpen(false)}
          onSubmit={onCreateZone}
        />
      )}

      {editingZone && (
        <ZoneModal
          title="Edit construction zone"
          subtitle="Requires owner or admin permission."
          initialValues={editingZone}
          submitLabel="Save changes"
          onClose={() => setEditingZone(null)}
          onSubmit={(payload) => onUpdateZone(editingZone.id, payload)}
        />
      )}

      {deletingZone && (
        <ConfirmDialog
          title={`Delete zone "${deletingZone.name}"?`}
          description="Existing inspection records linked to this zone will be preserved and marked as Unassigned."
          confirmLabel="Delete zone"
          busy={deleteBusy}
          error={deleteError}
          onConfirm={confirmDeleteZone}
          onCancel={() => setDeletingZone(null)}
        />
      )}
    </div>
  )
}
