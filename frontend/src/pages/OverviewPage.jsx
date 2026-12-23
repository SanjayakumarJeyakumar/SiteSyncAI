import { countGeotaggedRecords, mergeProjectRecords } from '../lib/records.js'
import { MapPanel } from '../components/MapPanel.jsx'
import {
  IconArrowRight,
  IconFolder,
  IconLayers,
  IconPin,
  IconPlus,
  IconScan,
  IconTrend,
  IconUpload,
} from '../components/Icons.jsx'
import {
  Button,
  EmptyState,
  PageHeader,
  StatCard,
  StatusIndicator,
} from '../components/ui.jsx'

export function OverviewPage({
  user,
  health,
  projects,
  selectedProject,
  zones,
  inspections,
  images,
  onNavigate,
  onOpenProject,
  onCreateProject,
  onOpenInspection,
}) {
  const records = mergeProjectRecords(inspections, images)
  const geotaggedCount = countGeotaggedRecords(records)
  const latestInspections = records.slice(0, 5)
  const isApiOnline = health?.status === 'healthy'
  const modelsLoaded = Boolean(health?.models_loaded)

  return (
    <div>
      <PageHeader
        eyebrow="SiteSyncAI Platform"
        title={user ? `Welcome back${user.full_name ? `, ${user.full_name.split(' ')[0]}` : ''}` : 'Construction intelligence workspace'}
        description="Monitor construction projects, link site photographs to physical zones, and inspect GroundingDINO detection and SAM 2.1 segmentation results."
        actions={
          user && (
            <>
              <Button variant="secondary" onClick={() => onNavigate('inspections')}>
                <IconUpload size={15} />
                Upload image
              </Button>
              <Button variant="primary" onClick={onCreateProject}>
                <IconPlus size={15} />
                New project
              </Button>
            </>
          )
        }
      />

      {!user && (
        <div className="auth-callout">
          <div>
            <div className="eyebrow">Authentication required</div>
            <h2>Sign in to access your construction workspace</h2>
            <p>
              Projects, construction zones, uploaded imagery, and AI inspection histories are protected by session-based authentication.
            </p>
          </div>
          <a className="btn btn-primary btn-md" href="/api/v1/auth/google/login">
            Sign in with Google
          </a>
        </div>
      )}

      <div className="stats-row">
        <StatCard
          label="Accessible projects"
          value={user ? projects.length : '—'}
          meta={user ? (selectedProject ? `Active: ${selectedProject.project_name}` : 'Select a project to view details') : 'Sign in to load'}
          icon={<IconFolder size={15} />}
          tone="accent"
        />
        <StatCard
          label={selectedProject ? 'Project inspections' : 'Inspections (select project)'}
          value={user && selectedProject ? inspections.length : '—'}
          meta={user && selectedProject ? `${images.length} stored site ${images.length === 1 ? 'image' : 'images'}` : 'Scoped to active project'}
          icon={<IconScan size={15} />}
        />
        <StatCard
          label={selectedProject ? 'Construction zones' : 'Zones (select project)'}
          value={user && selectedProject ? zones.length : '—'}
          meta={user && selectedProject ? `${geotaggedCount} geotagged ${geotaggedCount === 1 ? 'inspection' : 'inspections'}` : 'Scoped to active project'}
          icon={<IconLayers size={15} />}
        />
        <StatCard
          label="Vision runtime"
          value={health ? (modelsLoaded ? 'Ready' : 'Standby') : '—'}
          meta={health ? (health.gpu_available ? health.gpu_name || 'CUDA GPU detected' : 'CPU mode') : 'Checking /health'}
          icon={<IconPin size={15} />}
          tone={modelsLoaded ? 'accent' : 'neutral'}
        />
      </div>

      <div className="grid-overview">
        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <h2>Latest inspections</h2>
              <p>
                {selectedProject
                  ? `Recent image inspections for ${selectedProject.project_name}`
                  : 'Select an active project from the top bar to inspect recent activity.'}
              </p>
            </div>
            {selectedProject && (
              <Button variant="ghost" size="sm" onClick={() => onNavigate('inspections')}>
                View all <IconArrowRight size={14} />
              </Button>
            )}
          </div>

          {!user ? (
            <EmptyState
              compact
              icon={<IconScan size={18} />}
              title="Sign in to view inspections"
              description="Inspection records are scoped to projects you own or belong to."
            />
          ) : !selectedProject ? (
            <EmptyState
              compact
              icon={<IconFolder size={18} />}
              title="No active project selected"
              description="Open a project below or choose one in the header switcher to view its inspections and map."
              action={
                <Button variant="secondary" size="sm" onClick={() => onNavigate('projects')}>
                  Browse projects
                </Button>
              }
            />
          ) : latestInspections.length === 0 ? (
            <EmptyState
              compact
              icon={<IconUpload size={18} />}
              title="No inspections recorded yet"
              description="Upload a site image to run object detection, segmentation, and save an inspection record."
              action={
                <Button variant="primary" size="sm" onClick={() => onNavigate('inspections')}>
                  Upload first image
                </Button>
              }
            />
          ) : (
            <div className="feed-list">
              {latestInspections.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="feed-row feed-row-clickable"
                  onClick={() => onOpenInspection(item)}
                >
                  <div className="feed-row-main">
                    <strong>{item.original_filename}</strong>
                    <span>
                      {new Date(item.inspected_at).toLocaleString()}
                      {item.latitude != null ? ` · GPS ${item.latitude.toFixed(4)}, ${item.longitude.toFixed(4)}` : ' · No GPS metadata'}
                    </span>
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

        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <h2>System status</h2>
              <p>Live backend health from <span className="mono">/health</span>.</p>
            </div>
            <StatusIndicator tone={isApiOnline ? 'accent' : 'danger'} dot>
              {isApiOnline ? 'Online' : 'Offline'}
            </StatusIndicator>
          </div>

          <div className="service-line">
            <div>
              <strong>GroundingDINO</strong>
              <span>Open-vocabulary object detection</span>
            </div>
            <StatusIndicator tone={modelsLoaded ? 'accent' : 'neutral'}>
              {modelsLoaded ? 'Loaded' : 'Unavailable'}
            </StatusIndicator>
          </div>

          <div className="service-line">
            <div>
              <strong>SAM 2.1</strong>
              <span>Segmentation & mask overlay</span>
            </div>
            <StatusIndicator tone={modelsLoaded ? 'accent' : 'neutral'}>
              {modelsLoaded ? 'Loaded' : 'Unavailable'}
            </StatusIndicator>
          </div>

          <div className="service-line">
            <div>
              <strong>Progress engine</strong>
              <span>AI-estimated work-package rollup</span>
            </div>
            <StatusIndicator tone="warn">Planned</StatusIndicator>
          </div>

          <div className="alert alert-info" style={{ marginTop: 14 }}>
            <span>
              <IconTrend size={13} style={{ verticalAlign: '-2px', marginRight: 6 }} />
              No fabricated progress percentages are shown. Progress analytics will activate once work packages and verified estimation models are implemented.
            </span>
          </div>
        </section>
      </div>

      <div className="grid-overview">
        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <h2>Project locations</h2>
              <p>
                {selectedProject
                  ? `GPS-tagged inspections for ${selectedProject.project_name}`
                  : 'Select a project to plot its geotagged photographs.'}
              </p>
            </div>
            <Button variant="ghost" size="sm" onClick={() => onNavigate('map')}>
              Open map <IconArrowRight size={14} />
            </Button>
          </div>
          <MapPanel
            items={selectedProject ? records : []}
            height={280}
            onSelectItem={onOpenInspection}
          />
        </section>

        <section className="surface surface-pad">
          <div className="surface-head">
            <div>
              <h2>Projects</h2>
              <p>Quick access to your workspace.</p>
            </div>
            <Button variant="ghost" size="sm" onClick={() => onNavigate('projects')}>
              All projects <IconArrowRight size={14} />
            </Button>
          </div>

          {!user ? (
            <EmptyState
              compact
              icon={<IconFolder size={18} />}
              title="Authentication required"
              description="Sign in to view your construction projects."
            />
          ) : projects.length === 0 ? (
            <EmptyState
              compact
              icon={<IconFolder size={18} />}
              title="No projects yet"
              description="Create your first project to begin organizing zones and site inspections."
              action={
                <Button variant="primary" size="sm" onClick={onCreateProject}>
                  Create project
                </Button>
              }
            />
          ) : (
            <div className="feed-list">
              {projects.slice(0, 5).map((project) => (
                <button
                  key={project.id}
                  type="button"
                  className="feed-row feed-row-clickable"
                  onClick={() => onOpenProject(project.id)}
                >
                  <div className="feed-row-main">
                    <strong>{project.project_name}</strong>
                    <span>{project.location || 'Location not set'}</span>
                  </div>
                  <IconArrowRight size={14} style={{ color: 'var(--muted-light)' }} />
                </button>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
