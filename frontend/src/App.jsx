
import { useState } from 'react'
import './App.css'

const navigation = [
  { section: 'WORKSPACE', items: [
    { id: 'overview', icon: '▦', label: 'Overview' },
    { id: 'monitoring', icon: '▣', label: 'Image Monitoring' },
    { id: 'locations', icon: '⌖', label: 'Site Locations' },
  ]},
  { section: 'LOGISTICS', items: [
    { id: 'warehouses', icon: '▤', label: 'Warehouses' },
    { id: 'routes', icon: '⇢', label: 'Route Planning' },
  ]},
]

function Sidebar({ activePage, setActivePage }) {
  return (
    <aside className="sidebar">
      <div className="brand">
        <div className="brand-logo">S</div>
        <div>
          <h2>SiteSync<span>AI</span></h2>
          <p>CONSTRUCTION INTELLIGENCE</p>
        </div>
      </div>

      <div className="sidebar-content">
        {navigation.map((group) => (
          <div className="nav-group" key={group.section}>
            <p className="nav-heading">{group.section}</p>
            {group.items.map((item) => (
              <button
                key={item.id}
                className={`nav-item ${activePage === item.id ? 'active' : ''}`}
                onClick={() => setActivePage(item.id)}
              >
                <span className="nav-icon">{item.icon}</span>
                {item.label}
              </button>
            ))}
          </div>
        ))}
      </div>

      <div className="sidebar-bottom">
        <div className="system-status">
          <span className="status-dot" />
          <div>
            <strong>System Online</strong>
            <p>AI services connected</p>
          </div>
        </div>
        <div className="profile">
          <div className="avatar">AI</div>
          <div>
            <strong>Site Administrator</strong>
            <p>Project Workspace</p>
          </div>
        </div>
      </div>
    </aside>
  )
}

function Header({ activePage }) {
  const titles = {
    overview: ['Overview', 'Monitor your construction operations.'],
    monitoring: ['Image Monitoring', 'Upload and analyze construction images.'],
    locations: ['Site Locations', 'Explore your construction site locations.'],
    warehouses: ['Warehouses', 'Manage construction material sources.'],
    routes: ['Route Planning', 'Plan deliveries to construction sites.'],
  }

  const [title, subtitle] = titles[activePage]

  return (
    <header className="topbar">
      <div>
        <div className="breadcrumb">WORKSPACE / <span>{title.toUpperCase()}</span></div>
        <h1>{title}</h1>
        <p>{subtitle}</p>
      </div>
      <div className="topbar-right">
        <span className="today-label">CONSTRUCTION MONITORING PLATFORM</span>
        <div className="notification">♧</div>
      </div>
    </header>
  )
}

function StatCard({ label, value, detail, icon, color }) {
  return (
    <div className="stat-card">
      <div className="stat-top">
        <span>{label}</span>
        <div className={`stat-icon ${color}`}>{icon}</div>
      </div>
      <h2>{value}</h2>
      <p>{detail}</p>
    </div>
  )
}

function Overview({ setActivePage }) {
  return (
    <>
      <section className="welcome-banner">
        <div>
          <span className="eyebrow">INTELLIGENT CONSTRUCTION MONITORING</span>
          <h2>Monitor your sites.<br />Understand your progress.</h2>
          <p>Bring construction imagery and AI-powered insights into one workspace.</p>
          <button className="primary-button" onClick={() => setActivePage('monitoring')}>
            + Upload construction image
          </button>
        </div>
        <div className="banner-decoration">SITE<br />SYNC<br /><span>AI</span></div>
      </section>

      <div className="section-heading">
        <div>
          <h2>Workspace Overview</h2>
          <p>Your monitoring activity at a glance.</p>
        </div>
        <span className="live-label"><span className="status-dot" /> PLATFORM ACTIVE</span>
      </div>

      <section className="stats-grid">
        <StatCard label="Images Processed" value="—" detail="No historical records yet" icon="▧" color="blue" />
        <StatCard label="Objects Detected" value="—" detail="Awaiting project records" icon="◎" color="purple" />
        <StatCard label="Monitored Sites" value="—" detail="Site registration pending" icon="⌖" color="orange" />
        <StatCard label="AI Services" value="2 / 2" detail="GroundingDINO and SAM 2.1" icon="✦" color="green" />
      </section>

      <section className="content-grid">
        <div className="panel activity-panel">
          <div className="panel-heading">
            <div>
              <h2>Recent Activity</h2>
              <p>Latest construction monitoring operations.</p>
            </div>
            <span className="panel-tag">ACTIVITY</span>
          </div>
          <div className="empty-state">
            <div className="empty-icon">▤</div>
            <h3>No activity records yet</h3>
            <p>Upload your first construction image to start building your monitoring history.</p>
            <button className="text-button" onClick={() => setActivePage('monitoring')}>
              Start monitoring →
            </button>
          </div>
        </div>

        <div className="panel services-panel">
          <div className="panel-heading">
            <div>
              <h2>AI Services</h2>
              <p>Connected vision components.</p>
            </div>
          </div>
          <div className="service-row">
            <div className="service-symbol">D</div>
            <div><strong>GroundingDINO</strong><p>Object detection</p></div>
            <span className="service-online">Online</span>
          </div>
          <div className="service-row">
            <div className="service-symbol">S</div>
            <div><strong>SAM 2.1</strong><p>Image segmentation</p></div>
            <span className="service-online">Online</span>
          </div>
          <div className="service-note">
            Both models have loaded successfully in the backend environment.
          </div>
        </div>
      </section>
    </>
  )
}

function Monitoring({ uploadFile, loading, error, result }) {
  const [selectedFile, setSelectedFile] = useState(null)

  function handleFile(event) {
    const file = event.target.files?.[0]
    if (file) setSelectedFile(file)
  }

  return (
    <section className="panel monitoring-panel">
      <div className="panel-heading">
        <div>
          <h2>Upload Construction Image</h2>
          <p>Submit a site image for AI-powered object detection and segmentation.</p>
        </div>
        <span className="panel-tag">AI ANALYSIS</span>
      </div>

      <label className="upload-area">
        <input
          type="file"
          accept="image/jpeg,image/png,image/webp"
          onChange={handleFile}
        />
        <div className="upload-icon">↑</div>
        <h3>{selectedFile ? selectedFile.name : 'Choose a construction image'}</h3>
        <p>{selectedFile ? `${(selectedFile.size / 1024 / 1024).toFixed(2)} MB` : 'Drag and drop or browse your files'}</p>
        <span className="browse-button">Browse files</span>
        <small>JPEG, PNG or WEBP · Maximum 15 MB</small>
      </label>

      {error && <div className="error-message">{error}</div>}

      <button
        className="primary-button upload-submit"
        disabled={!selectedFile || loading}
        onClick={() => uploadFile(selectedFile)}
      >
        {loading ? 'Processing image...' : 'Upload and analyze'}
      </button>

      {result && (
        <div className="result-section">
          <h2>Analysis Results</h2>
          <div className="result-stats">
            <div><strong>{result.detection_count}</strong><span>Objects detected</span></div>
            <div><strong>{result.segmentation_count}</strong><span>Objects segmented</span></div>
          </div>
          <h3>Detected objects</h3>
          <div className="object-list">
            {result.objects.map((object) => (
              <div className="object-row" key={object.object_id}>
                <strong>{object.label}</strong>
                <span>Detection: {(object.detection_confidence * 100).toFixed(1)}%</span>
                <span>Segmentation: {(object.segmentation_score * 100).toFixed(1)}%</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  )
}

function PlaceholderPage({ activePage }) {
  const content = {
    locations: ['Site Locations', 'Geographic monitoring of construction sites will be implemented here.'],
    warehouses: ['Warehouse Management', 'Warehouse discovery and material availability will be implemented here.'],
    routes: ['Route Planning', 'Warehouse-to-construction-site route planning will be implemented here.'],
  }

  return (
    <div className="panel placeholder-panel">
      <div className="empty-icon">⌖</div>
      <h2>{content[activePage][0]}</h2>
      <p>{content[activePage][1]}</p>
      <span className="coming-soon">PLANNED MODULE</span>
    </div>
  )
}

function App() {
  const [activePage, setActivePage] = useState('overview')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState(null)

  async function uploadFile(file) {
    setLoading(true)
    setError('')
    setResult(null)

    try {
      const formData = new FormData()
      formData.append('file', file)

      const response = await fetch('http://127.0.0.1:8000/api/v1/images/upload', {
        method: 'POST',
        body: formData,
      })

      const data = await response.json()

      if (!response.ok) {
        throw new Error(data.detail || 'Image processing failed.')
      }

      setResult(data)
    } catch (err) {
      setError(err.message || 'Could not connect to the backend.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="app-layout">
      <Sidebar activePage={activePage} setActivePage={setActivePage} />
      <main className="main-area">
        <Header activePage={activePage} />
        <div className="page-content">
          {activePage === 'overview' && <Overview setActivePage={setActivePage} />}
          {activePage === 'monitoring' && (
            <Monitoring uploadFile={uploadFile} loading={loading} error={error} result={result} />
          )}
          {['locations', 'warehouses', 'routes'].includes(activePage) && (
            <PlaceholderPage activePage={activePage} />
          )}
        </div>
        <footer className="footer">SiteSyncAI · Construction Intelligence Platform</footer>
      </main>
    </div>
  )
}

export default App
