import { useEffect, useRef, useState } from 'react'
import {
  IconBox,
  IconChevronDown,
  IconFile,
  IconFolder,
  IconGrid,
  IconLogOut,
  IconMap,
  IconMenu,
  IconRoute,
  IconScan,
  IconSettings,
  IconTrend,
  IconUsers,
  IconX,
} from './Icons.jsx'

const NAV_GROUPS = [
  {
    label: 'Workspace',
    items: [
      { id: 'overview', label: 'Overview', icon: IconGrid },
      { id: 'projects', label: 'Projects', icon: IconFolder },
      { id: 'map', label: 'Site Map', icon: IconMap },
      { id: 'inspections', label: 'AI Inspections', icon: IconScan },
      { id: 'progress', label: 'Progress Analytics', icon: IconTrend, planned: true },
    ],
  },
  {
    label: 'Operations',
    items: [
      { id: 'warehouses', label: 'Materials & Warehouses', icon: IconBox, planned: true },
      { id: 'routes', label: 'Route Planning', icon: IconRoute, planned: true },
    ],
  },
  {
    label: 'Management',
    items: [
      { id: 'team', label: 'Team', icon: IconUsers, planned: true },
      { id: 'documents', label: 'Documents', icon: IconFile, planned: true },
      { id: 'settings', label: 'Settings', icon: IconSettings, planned: true },
    ],
  },
]

const PAGE_LABELS = {
  overview: 'Overview',
  projects: 'Projects',
  'project-workspace': 'Project Workspace',
  map: 'Site Map',
  inspections: 'AI Inspections',
  progress: 'Progress Analytics',
  warehouses: 'Materials & Warehouses',
  routes: 'Route Planning',
  team: 'Team',
  documents: 'Documents',
  settings: 'Settings',
}

function getInitials(user) {
  const source = user?.full_name || user?.email || ''
  const parts = source.trim().split(/\s+/).filter(Boolean)
  if (parts.length >= 2) return `${parts[0][0]}${parts[1][0]}`.toUpperCase()
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase()
  return 'SS'
}

export function AppSidebar({
  activePage,
  onNavigate,
  mobileOpen,
  onCloseMobile,
  health,
}) {
  const isOnline = health?.status === 'healthy'
  const modelsLoaded = Boolean(health?.models_loaded)

  return (
    <>
      {mobileOpen && (
        <div
          className="sidebar-backdrop"
          onClick={onCloseMobile}
          aria-hidden="true"
        />
      )}
      <aside className={`sidebar ${mobileOpen ? 'sidebar-open' : ''}`}>
        <div className="sidebar-brand">
          <button
            type="button"
            className="brand-mark-btn"
            onClick={() => {
              onNavigate('overview')
              onCloseMobile()
            }}
          >
            <span className="brand-mark" aria-hidden="true">S</span>
            <span className="brand-copy">
              <strong>SiteSync<span>AI</span></strong>
              <small>Construction Intelligence</small>
            </span>
          </button>
          <button
            type="button"
            className="icon-button sidebar-close-btn"
            aria-label="Close navigation"
            onClick={onCloseMobile}
          >
            <IconX size={16} />
          </button>
        </div>

        <nav className="sidebar-nav" aria-label="Main navigation">
          {NAV_GROUPS.map((group) => (
            <div className="nav-section" key={group.label}>
              <div className="nav-section-label">{group.label}</div>
              {group.items.map((item) => {
                const Icon = item.icon
                const isActive =
                  activePage === item.id ||
                  (activePage === 'project-workspace' && item.id === 'projects')
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`nav-link ${isActive ? 'active' : ''}`}
                    aria-current={isActive ? 'page' : undefined}
                    onClick={() => {
                      onNavigate(item.id)
                      onCloseMobile()
                    }}
                  >
                    <Icon size={16} className="nav-link-icon" />
                    <span className="nav-link-label">{item.label}</span>
                    {item.planned && <span className="nav-planned-tag">Plan</span>}
                  </button>
                )
              })}
            </div>
          ))}
        </nav>

        <div className="sidebar-footer">
          <div className="runtime-card">
            <span
              className={`runtime-dot ${isOnline ? 'online' : 'offline'}`}
              aria-hidden="true"
            />
            <div className="runtime-copy">
              <strong>{isOnline ? 'API Connected' : 'API Unreachable'}</strong>
              <span>
                {isOnline
                  ? modelsLoaded
                    ? 'Vision models loaded'
                    : 'Models not loaded'
                  : 'Check backend service'}
              </span>
            </div>
          </div>
        </div>
      </aside>
    </>
  )
}

export function AppHeader({
  activePage,
  selectedProject,
  projects,
  onSelectProject,
  user,
  authLoading,
  onLogout,
  onOpenMobile,
}) {
  const [menuOpen, setMenuOpen] = useState(false)
  const menuRef = useRef(null)

  useEffect(() => {
    if (!menuOpen) return undefined
    function handleOutside(event) {
      if (menuRef.current && !menuRef.current.contains(event.target)) {
        setMenuOpen(false)
      }
    }
    window.addEventListener('mousedown', handleOutside)
    return () => window.removeEventListener('mousedown', handleOutside)
  }, [menuOpen])

  const pageLabel = PAGE_LABELS[activePage] || 'Workspace'

  return (
    <header className="topbar">
      <div className="topbar-left">
        <button
          type="button"
          className="icon-button mobile-menu-btn"
          aria-label="Open navigation"
          onClick={onOpenMobile}
        >
          <IconMenu size={18} />
        </button>

        <div className="breadcrumb" aria-label="Breadcrumb">
          <span>Workspace</span>
          <span className="breadcrumb-sep">/</span>
          {activePage === 'project-workspace' && selectedProject ? (
            <>
              <span>Projects</span>
              <span className="breadcrumb-sep">/</span>
              <strong>{selectedProject.project_name}</strong>
            </>
          ) : (
            <strong>{pageLabel}</strong>
          )}
        </div>
      </div>

      <div className="topbar-right">
        {projects.length > 0 && (
          <div className="project-switcher">
            <label htmlFor="global-project-switcher" className="sr-only">
              Active project
            </label>
            <select
              id="global-project-switcher"
              value={selectedProject?.id || ''}
              onChange={(event) => onSelectProject(event.target.value)}
            >
              <option value="">All projects</option>
              {projects.map((project) => (
                <option key={project.id} value={project.id}>
                  {project.project_name}
                </option>
              ))}
            </select>
            <IconChevronDown size={14} className="project-switcher-chevron" />
          </div>
        )}

        <div className="account-menu" ref={menuRef}>
          {authLoading ? (
            <span className="topbar-muted">Checking session…</span>
          ) : user ? (
            <>
              <button
                type="button"
                className="account-trigger"
                aria-expanded={menuOpen}
                onClick={() => setMenuOpen((prev) => !prev)}
              >
                <span className="avatar">{getInitials(user)}</span>
                <span className="account-trigger-name">
                  {user.full_name || user.email}
                </span>
                <IconChevronDown size={14} />
              </button>
              {menuOpen && (
                <div className="account-dropdown" role="menu">
                  <div className="account-dropdown-head">
                    <strong>{user.full_name || 'Account'}</strong>
                    <span>{user.email}</span>
                  </div>
                  <button
                    type="button"
                    className="account-dropdown-item"
                    role="menuitem"
                    onClick={() => {
                      setMenuOpen(false)
                      onLogout()
                    }}
                  >
                    <IconLogOut size={15} />
                    Sign out
                  </button>
                </div>
              )}
            </>
          ) : (
            <a className="btn btn-primary btn-sm" href="/api/v1/auth/google/login">
              Sign in with Google
            </a>
          )}
        </div>
      </div>
    </header>
  )
}
