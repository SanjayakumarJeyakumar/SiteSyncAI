import {
  IconBox,
  IconFile,
  IconRoute,
  IconSettings,
  IconTrend,
  IconUsers,
} from '../components/Icons.jsx'
import { PageHeader, StatusIndicator } from '../components/ui.jsx'

const PLANNED_CONFIG = {
  progress: {
    eyebrow: 'Analytics · Planned Module',
    title: 'Progress Analytics',
    description:
      'Evidence-backed and AI-estimated construction progress calculations will appear here once work packages, quantities, and estimation models are implemented.',
    icon: IconTrend,
    note: 'No fabricated percentages are displayed. Progress requires defined work packages, planned quantities, weights, and linked inspection evidence.',
    cards: [
      { title: 'Work packages & weights', detail: 'Planned quantities, units, dates, and baseline activity weights per zone.' },
      { title: 'AI-estimated progress', detail: 'Transparent estimated quantities with confidence scores and provenance.' },
      { title: 'Historical snapshots', detail: 'Planned-versus-actual trends and schedule variance over time.' },
    ],
  },
  warehouses: {
    eyebrow: 'Operations · Planned Module',
    title: 'Materials & Warehouses',
    description:
      'Material inventory, stock levels, supplier deliveries, and allocation to construction activities are planned for a future backend phase.',
    icon: IconBox,
    note: 'No warehouse or inventory endpoints exist in the current FastAPI backend.',
    cards: [
      { title: 'Material catalog', detail: 'Track cement, rebar, aggregates, bricks, and site consumables.' },
      { title: 'Warehouse stock', detail: 'Monitor on-hand quantities across storage locations.' },
      { title: 'Activity allocation', detail: 'Connect material consumption to project work packages.' },
    ],
  },
  routes: {
    eyebrow: 'Operations · Planned Module',
    title: 'Route Planning',
    description:
      'Physical site access routing between gates, warehouses, and construction zones will be implemented separately from schedule dependencies.',
    icon: IconRoute,
    note: 'No road-network graph or routing engine is configured yet.',
    cards: [
      { title: 'Site road network', detail: 'Model entrances, internal paths, and vehicle restrictions.' },
      { title: 'Inspection routes', detail: 'Compute practical routes between active construction zones.' },
      { title: 'Closure awareness', detail: 'Exclude blocked or restricted segments during routing.' },
    ],
  },
  team: {
    eyebrow: 'Management · Planned Module',
    title: 'Team & Permissions',
    description:
      'Project memberships and invitation database models exist, but invitation and member-management API endpoints are not yet implemented.',
    icon: IconUsers,
    note: 'Backend models `project_members` and `project_invitations` are already migrated.',
    cards: [
      { title: 'Member directory', detail: 'View project owners, admins, engineers, and viewers.' },
      { title: 'Email invitations', detail: 'Send secure token-based project invites with expiry.' },
      { title: 'Role-based access', detail: 'Manage zone and inspection permissions per member.' },
    ],
  },
  documents: {
    eyebrow: 'Management · Planned Module',
    title: 'Documents & BOQ',
    description:
      'Upload and structured parsing for construction drawings, schedules, BOQs, and inspection reports via OCR and validated LLM extraction.',
    icon: IconFile,
    note: 'No OCR or document-intelligence endpoints are implemented yet.',
    cards: [
      { title: 'BOQ ingestion', detail: 'Extract activities, planned quantities, and units with review.' },
      { title: 'Schedule files', detail: 'Import baseline dates and milestones for variance tracking.' },
      { title: 'Report archive', detail: 'Store dated PDF and evidence-backed monitoring reports.' },
    ],
  },
  settings: {
    eyebrow: 'Management · Planned Module',
    title: 'Settings',
    description:
      'Workspace configuration, default detection prompt profiles, notification preferences, and deployment options.',
    icon: IconSettings,
    note: 'Prompt profiles can already be selected per upload in AI Inspections.',
    cards: [
      { title: 'Detection defaults', detail: 'Configure preferred GroundingDINO prompt profile per project.' },
      { title: 'Map & CRS settings', detail: 'Manage coordinate reference systems for future GIS/BIM.' },
      { title: 'Session security', detail: 'Review active database-backed login sessions.' },
    ],
  },
}

export function PlannedPage({ moduleId }) {
  const config = PLANNED_CONFIG[moduleId] || PLANNED_CONFIG.progress
  const Icon = config.icon

  return (
    <div>
      <PageHeader
        eyebrow={config.eyebrow}
        title={config.title}
        description={config.description}
        actions={<StatusIndicator tone="warn">Planned — Backend pending</StatusIndicator>}
      />

      <div className="planned-hero">
        <div className="planned-hero-icon">
          <Icon size={20} />
        </div>
        <h2>Module roadmap</h2>
        <p>{config.note}</p>

        <div className="planned-grid">
          {config.cards.map((card) => (
            <div className="planned-item" key={card.title}>
              <strong>{card.title}</strong>
              <span>{card.detail}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
