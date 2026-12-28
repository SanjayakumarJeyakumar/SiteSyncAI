import { useCallback, useEffect, useRef, useState } from 'react'
import {
  createProject,
  createProjectZone,
  deleteProject,
  deleteProjectZone,
  getCurrentUser,
  getHealth,
  listProjectImages,
  listProjectInspections,
  listProjects,
  listProjectZones,
  logoutUser,
  updateProject,
  updateProjectZone,
} from './lib/api.js'
import {
  createProjectRequestController,
  runGuardedProjectRequest,
} from './lib/projectRequests.js'
import { clearAllStoredJobs } from './lib/jobStorage.js'
import { AppHeader, AppSidebar } from './components/AppShell.jsx'
import { Toast } from './components/ui.jsx'
import { OverviewPage } from './pages/OverviewPage.jsx'
import { ProjectsPage } from './pages/ProjectsPage.jsx'
import { ProjectWorkspace } from './pages/ProjectWorkspace.jsx'
import { InspectionsPage } from './pages/InspectionsPage.jsx'
import { SiteMapPage } from './pages/SiteMapPage.jsx'
import { DocumentsModulePage } from './pages/DocumentsPage.jsx'
import { PlannedPage } from './pages/PlannedPages.jsx'

const PLANNED_PAGES = new Set([
  'progress',
  'warehouses',
  'routes',
  'team',
  'settings',
])

export default function App() {
  const [activePage, setActivePage] = useState('overview')
  const [mobileOpen, setMobileOpen] = useState(false)
  const [health, setHealth] = useState(null)

  const [user, setUser] = useState(null)
  const [authLoading, setAuthLoading] = useState(true)

  const [projects, setProjects] = useState([])
  const [selectedProjectId, setSelectedProjectId] = useState(null)
  const [createProjectOpen, setCreateProjectOpen] = useState(false)

  const [images, setImages] = useState([])
  const [zones, setZones] = useState([])
  const [zonesLoading, setZonesLoading] = useState(false)
  const [zonesError, setZonesError] = useState('')
  const [inspections, setInspections] = useState([])
  const [inspectionsLoading, setInspectionsLoading] = useState(false)
  const [inspectionsError, setInspectionsError] = useState('')

  const [inspectionSeed, setInspectionSeed] = useState(null)
  const [mapSeed, setMapSeed] = useState(null)
  const [zoneSeed, setZoneSeed] = useState('')

  const [notice, setNotice] = useState(null)

  const selectedProject =
    projects.find((project) => project.id === selectedProjectId) || null

  const requestControllerRef = useRef(null)

  const getRequestController = useCallback(() => {
    if (!requestControllerRef.current || requestControllerRef.current.isDisposed()) {
      requestControllerRef.current = createProjectRequestController()
    }
    return requestControllerRef.current
  }, [])

  useEffect(() => {
    const controller = getRequestController()
    return () => {
      controller.dispose()
    }
  }, [getRequestController])

  const clearProjectContext = useCallback(() => {
    getRequestController().setActiveProject(null)
    setImages([])
    setZones([])
    setZonesLoading(false)
    setZonesError('')
    setInspections([])
    setInspectionsLoading(false)
    setInspectionsError('')
  }, [getRequestController])

  const loadZones = useCallback(
    async (projectId) => {
      const controller = getRequestController()
      if (!projectId) {
        controller.clearResource('zones')
        setZones([])
        setZonesLoading(false)
        setZonesError('')
        return
      }
      await runGuardedProjectRequest({
        controller,
        resource: 'zones',
        projectId,
        fetcher: (signal) => listProjectZones(projectId, { signal }),
        onStart: () => {
          setZonesLoading(true)
          setZonesError('')
        },
        onSuccess: (data) => {
          setZones(data)
        },
        onError: (err) => {
          setZones([])
          setZonesError(err.message || 'Could not load construction zones.')
        },
        onSettled: () => {
          setZonesLoading(false)
        },
      })
    },
    [getRequestController],
  )

  const loadInspections = useCallback(
    async (projectId) => {
      const controller = getRequestController()
      if (!projectId) {
        controller.clearResource('inspections')
        setInspections([])
        setInspectionsLoading(false)
        setInspectionsError('')
        return
      }
      await runGuardedProjectRequest({
        controller,
        resource: 'inspections',
        projectId,
        fetcher: (signal) => listProjectInspections(projectId, { signal }),
        onStart: () => {
          setInspectionsLoading(true)
          setInspectionsError('')
        },
        onSuccess: (data) => {
          setInspections(data)
        },
        onError: (err) => {
          setInspections([])
          setInspectionsError(err.message || 'Could not load inspection history.')
        },
        onSettled: () => {
          setInspectionsLoading(false)
        },
      })
    },
    [getRequestController],
  )

  const loadImages = useCallback(
    async (projectId) => {
      const controller = getRequestController()
      if (!projectId) {
        controller.clearResource('images')
        setImages([])
        return
      }
      await runGuardedProjectRequest({
        controller,
        resource: 'images',
        projectId,
        fetcher: (signal) => listProjectImages(projectId, { signal }),
        onSuccess: (data) => {
          setImages(data)
        },
        onError: () => {
          setImages([])
        },
      })
    },
    [getRequestController],
  )

  const loadProjectContext = useCallback(
    async (projectId) => {
      if (!projectId) {
        clearProjectContext()
        return
      }
      const controller = getRequestController()
      const switchingProjects = controller.getActiveProjectId() !== projectId
      controller.setActiveProject(projectId)
      if (switchingProjects) {
        // Prevent previous-project records or errors from flashing while the
        // newly selected project is loading.
        setImages([])
        setZones([])
        setZonesError('')
        setInspections([])
        setInspectionsError('')
      }
      await Promise.all([
        loadImages(projectId),
        loadZones(projectId),
        loadInspections(projectId),
      ])
    },
    [clearProjectContext, getRequestController, loadImages, loadZones, loadInspections],
  )

  useEffect(() => {
    getHealth()
      .then(setHealth)
      .catch(() => setHealth({ status: 'offline', models_loaded: false }))
  }, [])

  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const loginStatus = params.get('login')
    if (loginStatus) {
      window.history.replaceState({}, '', window.location.pathname)
    }

    getCurrentUser()
      .then(async (currentUser) => {
        setUser(currentUser)
        try {
          const data = await listProjects()
          setProjects(data)
          if (data.length > 0) {
            setSelectedProjectId(data[0].id)
            loadProjectContext(data[0].id)
          }
        } catch {
          setProjects([])
        }
        if (loginStatus === 'success') {
          setNotice({ message: 'Signed in successfully.', tone: 'success' })
        }
      })
      .catch(() => {
        setUser(null)
        setProjects([])
        if (loginStatus && loginStatus !== 'success') {
          setNotice({ message: 'Sign-in could not be completed. Please try again.', tone: 'error' })
        }
      })
      .finally(() => setAuthLoading(false))
  }, [loadProjectContext])

  async function handleLogout() {
    try {
      await logoutUser()
    } catch {
      // Clear local session state even if network call fails
    }
    clearAllStoredJobs()
    setUser(null)
    setProjects([])
    setSelectedProjectId(null)
    clearProjectContext()
    setActivePage('overview')
    setNotice({ message: 'Signed out.', tone: 'success' })
  }

  function handleSelectProject(projectId) {
    const nextId = projectId || null
    setSelectedProjectId(nextId)
    setInspectionSeed(null)
    setMapSeed(null)
    setZoneSeed('')
    loadProjectContext(nextId)
  }

  function handleOpenProject(projectId) {
    setSelectedProjectId(projectId)
    setInspectionSeed(null)
    setMapSeed(null)
    setZoneSeed('')
    loadProjectContext(projectId)
    setActivePage('project-workspace')
  }

  async function handleCreateProject(payload) {
    const created = await createProject(payload)
    setProjects((current) => [created, ...current])
    setSelectedProjectId(created.id)
    clearProjectContext()
    setNotice({ message: `Created project "${created.project_name}".`, tone: 'success' })
    setActivePage('project-workspace')
    return created
  }

  async function handleUpdateProject(projectId, payload) {
    const updated = await updateProject(projectId, payload)
    setProjects((current) =>
      current.map((item) => (item.id === projectId ? updated : item)),
    )
    setNotice({ message: `Updated "${updated.project_name}".`, tone: 'success' })
    return updated
  }

  async function handleDeleteProject(projectId) {
    await deleteProject(projectId)
    setProjects((current) => {
      const next = current.filter((item) => item.id !== projectId)
      if (selectedProjectId === projectId) {
        const fallbackId = next[0]?.id || null
        setSelectedProjectId(fallbackId)
        loadProjectContext(fallbackId)
        if (activePage === 'project-workspace') {
          setActivePage('projects')
        }
      }
      return next
    })
    setNotice({ message: 'Project deleted.', tone: 'success' })
  }

  async function handleCreateZone(projectId, payload) {
    const created = await createProjectZone(projectId, payload)
    setZones((current) =>
      [...current, created].sort((a, b) => a.name.localeCompare(b.name)),
    )
    setNotice({ message: `Created zone "${created.name}".`, tone: 'success' })
    return created
  }

  async function handleUpdateZone(projectId, zoneId, payload) {
    const updated = await updateProjectZone(projectId, zoneId, payload)
    setZones((current) =>
      current
        .map((item) => (item.id === zoneId ? updated : item))
        .sort((a, b) => a.name.localeCompare(b.name)),
    )
    loadInspections(projectId)
    setNotice({ message: `Updated zone "${updated.name}".`, tone: 'success' })
    return updated
  }

  async function handleDeleteZone(projectId, zoneId) {
    await deleteProjectZone(projectId, zoneId)
    setZones((current) => current.filter((item) => item.id !== zoneId))
    loadInspections(projectId)
    setNotice({ message: 'Zone deleted. Linked inspections are now Unassigned.', tone: 'success' })
  }

  function handleOpenInspection(item) {
    setInspectionSeed(item.id)
    setZoneSeed('')
    setActivePage('inspections')
  }

  function handleShowOnMap(item) {
    setMapSeed(item.id)
    setActivePage('map')
  }

  return (
    <div className="shell">
      <AppSidebar
        activePage={activePage}
        onNavigate={(page) => {
          setActivePage(page)
          if (page !== 'inspections') setInspectionSeed(null)
          if (page !== 'map') setMapSeed(null)
        }}
        mobileOpen={mobileOpen}
        onCloseMobile={() => setMobileOpen(false)}
        health={health}
      />

      <div className="shell-main">
        <AppHeader
          activePage={activePage}
          selectedProject={selectedProject}
          projects={projects}
          onSelectProject={handleSelectProject}
          user={user}
          authLoading={authLoading}
          onLogout={handleLogout}
          onOpenMobile={() => setMobileOpen(true)}
        />

        <main className="shell-content">
          {activePage === 'overview' && (
            <OverviewPage
              user={user}
              health={health}
              projects={projects}
              selectedProject={selectedProject}
              zones={zones}
              inspections={inspections}
              images={images}
              onNavigate={setActivePage}
              onOpenProject={handleOpenProject}
              onCreateProject={() => {
                setActivePage('projects')
                setCreateProjectOpen(true)
              }}
              onOpenInspection={handleOpenInspection}
            />
          )}

          {activePage === 'projects' && (
            <ProjectsPage
              user={user}
              projects={projects}
              createModalOpen={createProjectOpen}
              onOpenCreateModal={() => setCreateProjectOpen(true)}
              onCloseCreateModal={() => setCreateProjectOpen(false)}
              onCreateProject={handleCreateProject}
              onUpdateProject={handleUpdateProject}
              onDeleteProject={handleDeleteProject}
              onOpenProject={handleOpenProject}
            />
          )}

          {activePage === 'project-workspace' && selectedProject && (
            <ProjectWorkspace
              key={selectedProject.id}
              project={selectedProject}
              user={user}
              images={images}
              zones={zones}
              zonesLoading={zonesLoading}
              zonesError={zonesError}
              inspections={inspections}
              inspectionsLoading={inspectionsLoading}
              inspectionsError={inspectionsError}
              onRetryZones={() => loadZones(selectedProject.id)}
              onRetryInspections={() => loadInspections(selectedProject.id)}
              onCreateZone={(payload) => handleCreateZone(selectedProject.id, payload)}
              onUpdateZone={(zoneId, payload) =>
                handleUpdateZone(selectedProject.id, zoneId, payload)
              }
              onDeleteZone={(zoneId) => handleDeleteZone(selectedProject.id, zoneId)}
              onRefreshContext={() => loadProjectContext(selectedProject.id)}
              onNotice={setNotice}
              onBack={() => setActivePage('projects')}
            />
          )}

          {activePage === 'inspections' && (
            <InspectionsPage
              user={user}
              projects={projects}
              selectedProject={selectedProject}
              onSelectProject={handleSelectProject}
              zones={zones}
              zonesError={zonesError}
              images={images}
              inspections={inspections}
              inspectionsLoading={inspectionsLoading}
              inspectionsError={inspectionsError}
              initialZoneId={zoneSeed}
              initialInspectionId={inspectionSeed}
              onRetryInspections={() =>
                selectedProject && loadInspections(selectedProject.id)
              }
              onUploadComplete={() =>
                selectedProject && loadProjectContext(selectedProject.id)
              }
              onShowOnMap={handleShowOnMap}
              onGoToProjects={() => setActivePage('projects')}
            />
          )}

          {activePage === 'map' && (
            <SiteMapPage
              user={user}
              projects={projects}
              selectedProject={selectedProject}
              onSelectProject={handleSelectProject}
              images={images}
              inspections={inspections}
              initialSelectedId={mapSeed}
              onOpenInspection={handleOpenInspection}
            />
          )}

          {activePage === 'documents' && (
            <DocumentsModulePage
              projects={projects}
              selectedProject={selectedProject}
              onSelectProject={handleSelectProject}
              user={user}
              onNotice={setNotice}
              onGoToProjects={() => setActivePage('projects')}
            />
          )}

          {PLANNED_PAGES.has(activePage) && (
            <PlannedPage moduleId={activePage} />
          )}
        </main>

        <footer className="shell-footer">
          <span>SiteSyncAI · Construction Intelligence Platform</span>
          <span>GroundingDINO · SAM 2.1 · Leaflet / OpenStreetMap</span>
        </footer>
      </div>

      <Toast notice={notice} onDismiss={() => setNotice(null)} />
    </div>
  )
}
