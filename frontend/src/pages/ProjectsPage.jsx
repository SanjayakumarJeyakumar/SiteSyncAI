import { useMemo, useState } from 'react'
import {
  IconEdit,
  IconFolder,
  IconPin,
  IconPlus,
  IconSearch,
  IconTrash,
} from '../components/Icons.jsx'
import {
  Button,
  ConfirmDialog,
  EmptyState,
  FilterBar,
  Modal,
  PageHeader,
  StatusIndicator,
} from '../components/ui.jsx'

function ProjectFormModal({
  title,
  subtitle,
  initialValues,
  submitLabel,
  onClose,
  onSubmit,
}) {
  const [projectName, setProjectName] = useState(initialValues?.project_name || '')
  const [location, setLocation] = useState(initialValues?.location || '')
  const [description, setDescription] = useState(initialValues?.description || '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function handleSubmit(event) {
    event.preventDefault()
    setError('')
    const trimmed = projectName.trim()
    if (!trimmed) {
      setError('Project name is required.')
      return
    }

    setBusy(true)
    try {
      await onSubmit({
        project_name: trimmed,
        location: location.trim() || null,
        description: description.trim() || null,
      })
      onClose()
    } catch (err) {
      setError(err.message || 'Could not save project.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal title={title} subtitle={subtitle} onClose={onClose}>
      <form className="form-stack" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="project-name-input">Project name</label>
          <input
            id="project-name-input"
            required
            maxLength={255}
            placeholder="e.g., North Campus Structural Expansion"
            value={projectName}
            onChange={(event) => setProjectName(event.target.value)}
            disabled={busy}
          />
        </div>
        <div className="field">
          <label htmlFor="project-location-input">Location</label>
          <input
            id="project-location-input"
            maxLength={500}
            placeholder="City, region, or site address"
            value={location}
            onChange={(event) => setLocation(event.target.value)}
            disabled={busy}
          />
        </div>
        <div className="field">
          <label htmlFor="project-desc-input">Description</label>
          <textarea
            id="project-desc-input"
            placeholder="Brief scope summary for this construction project"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            disabled={busy}
          />
        </div>
        {error && <div className="alert alert-error">{error}</div>}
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

export function ProjectsPage({
  user,
  projects,
  createModalOpen,
  onOpenCreateModal,
  onCloseCreateModal,
  onCreateProject,
  onUpdateProject,
  onDeleteProject,
  onOpenProject,
}) {
  const [search, setSearch] = useState('')
  const [viewMode, setViewMode] = useState('cards')
  const [editingProject, setEditingProject] = useState(null)
  const [deletingProject, setDeletingProject] = useState(null)
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [deleteError, setDeleteError] = useState('')

  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase()
    if (!query) return projects
    return projects.filter((project) =>
      [project.project_name, project.location, project.description]
        .filter(Boolean)
        .some((value) => value.toLowerCase().includes(query)),
    )
  }, [projects, search])

  async function confirmDelete() {
    if (!deletingProject) return
    setDeleteBusy(true)
    setDeleteError('')
    try {
      await onDeleteProject(deletingProject.id)
      setDeletingProject(null)
    } catch (err) {
      setDeleteError(err.message || 'Could not delete project.')
    } finally {
      setDeleteBusy(false)
    }
  }

  return (
    <div>
      <PageHeader
        eyebrow="Workspace"
        title="Projects"
        description="Manage construction sites, review monitoring activity, and open project workspaces."
        actions={
          user && (
            <Button variant="primary" onClick={onOpenCreateModal}>
              <IconPlus size={15} />
              Create project
            </Button>
          )
        }
      />

      {!user ? (
        <EmptyState
          icon={<IconFolder size={20} />}
          title="Sign in to view projects"
          description="Your projects are protected by Google OAuth authentication."
          action={
            <a className="btn btn-primary btn-md" href="/api/v1/auth/google/login">
              Sign in with Google
            </a>
          }
        />
      ) : (
        <>
          <FilterBar>
            <div className="search-input">
              <IconSearch size={15} />
              <input
                type="search"
                placeholder="Search by project name, location, or description…"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            </div>

            <div className="segmented-control" role="tablist" aria-label="Project layout">
              <button
                type="button"
                className={`segmented-btn ${viewMode === 'cards' ? 'active' : ''}`}
                onClick={() => setViewMode('cards')}
              >
                Cards
              </button>
              <button
                type="button"
                className={`segmented-btn ${viewMode === 'table' ? 'active' : ''}`}
                onClick={() => setViewMode('table')}
              >
                Table
              </button>
            </div>
          </FilterBar>

          {filtered.length === 0 ? (
            <EmptyState
              icon={<IconFolder size={20} />}
              title={projects.length === 0 ? 'No projects yet' : 'No matching projects'}
              description={
                projects.length === 0
                  ? 'Create a project to start organizing construction zones, site photographs, and AI inspections.'
                  : 'Adjust your search query to find another project.'
              }
              action={
                projects.length === 0 && (
                  <Button variant="primary" onClick={onOpenCreateModal}>
                    <IconPlus size={15} />
                    Create your first project
                  </Button>
                )
              }
            />
          ) : viewMode === 'cards' ? (
            <div className="project-cards">
              {filtered.map((project) => (
                <article className="project-card" key={project.id}>
                  <div className="project-card-head">
                    <button
                      type="button"
                      className="project-card-title"
                      onClick={() => onOpenProject(project.id)}
                    >
                      {project.project_name}
                    </button>
                    <div className="project-card-actions">
                      <button
                        type="button"
                        className="icon-button"
                        aria-label={`Edit ${project.project_name}`}
                        title="Edit project"
                        onClick={() => setEditingProject(project)}
                      >
                        <IconEdit size={14} />
                      </button>
                      <button
                        type="button"
                        className="icon-button"
                        aria-label={`Delete ${project.project_name}`}
                        title="Delete project"
                        onClick={() => {
                          setDeleteError('')
                          setDeletingProject(project)
                        }}
                      >
                        <IconTrash size={14} />
                      </button>
                    </div>
                  </div>
                  <p className="project-card-desc">
                    {project.description || 'No description added.'}
                  </p>
                  <div className="project-card-meta">
                    <IconPin size={13} />
                    <span>{project.location || 'Location not set'}</span>
                  </div>
                  <div className="project-card-foot">
                    <span>Updated {new Date(project.updated_at || project.created_at).toLocaleDateString()}</span>
                    <Button variant="secondary" size="sm" onClick={() => onOpenProject(project.id)}>
                      Open workspace
                    </Button>
                  </div>
                </article>
              ))}
            </div>
          ) : (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Project</th>
                    <th>Location</th>
                    <th>Status</th>
                    <th>Updated</th>
                    <th style={{ textAlign: 'right' }}>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {filtered.map((project) => (
                    <tr key={project.id}>
                      <td>
                        <button
                          type="button"
                          className="table-link"
                          onClick={() => onOpenProject(project.id)}
                        >
                          {project.project_name}
                        </button>
                      </td>
                      <td>{project.location || '—'}</td>
                      <td>
                        <StatusIndicator tone="accent" dot>
                          Active
                        </StatusIndicator>
                      </td>
                      <td className="mono">
                        {new Date(project.updated_at || project.created_at).toLocaleDateString()}
                      </td>
                      <td>
                        <div className="table-actions">
                          <Button variant="ghost" size="sm" onClick={() => onOpenProject(project.id)}>
                            Open
                          </Button>
                          <button
                            type="button"
                            className="icon-button"
                            aria-label={`Edit ${project.project_name}`}
                            onClick={() => setEditingProject(project)}
                          >
                            <IconEdit size={14} />
                          </button>
                          <button
                            type="button"
                            className="icon-button"
                            aria-label={`Delete ${project.project_name}`}
                            onClick={() => {
                              setDeleteError('')
                              setDeletingProject(project)
                            }}
                          >
                            <IconTrash size={14} />
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}

      {createModalOpen && (
        <ProjectFormModal
          title="Create project"
          subtitle="Set up a new construction monitoring workspace."
          submitLabel="Create project"
          onClose={onCloseCreateModal}
          onSubmit={onCreateProject}
        />
      )}

      {editingProject && (
        <ProjectFormModal
          title="Edit project"
          subtitle="Requires owner or admin permission."
          initialValues={editingProject}
          submitLabel="Save changes"
          onClose={() => setEditingProject(null)}
          onSubmit={(payload) => onUpdateProject(editingProject.id, payload)}
        />
      )}

      {deletingProject && (
        <ConfirmDialog
          title={`Delete "${deletingProject.project_name}"?`}
          description="Only the project owner can delete a project. Associated zones, files, and inspection records will be permanently removed."
          confirmLabel="Delete project"
          busy={deleteBusy}
          error={deleteError}
          onConfirm={confirmDelete}
          onCancel={() => setDeletingProject(null)}
        />
      )}
    </div>
  )
}
