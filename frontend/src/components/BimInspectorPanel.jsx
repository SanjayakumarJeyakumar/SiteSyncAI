import { useEffect, useRef, useState } from 'react'
import { getBimElementDetail } from '../lib/bimApi.js'
import { getVisibleSetEntries } from '../lib/bimInspector.js'
import { Button, ErrorState, LoadingState } from './ui.jsx'

function renderValue(value) {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'boolean') return value ? 'Yes' : 'No'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function GroupedSets({ title, sets, emptyLabel }) {
  const entries = getVisibleSetEntries(sets)
  return (
    <div style={{ marginTop: 12 }}>
      <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>{title}</div>
      {entries.length === 0 ? (
        <div style={{ fontSize: 12, color: 'var(--text-secondary, #5c5a52)' }}>{emptyLabel}</div>
      ) : (
        entries.map(([setName, props]) => (
          <div
            key={setName}
            style={{
              marginBottom: 8,
              padding: '8px 10px',
              borderRadius: 6,
              background: '#ffffff',
              border: '1px solid var(--border-subtle, #e2e0d8)',
            }}
          >
            <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 4 }}>{setName}</div>
            {props && typeof props === 'object' ? (
              <dl style={{ margin: 0, display: 'grid', gridTemplateColumns: '1fr auto', gap: '3px 10px', fontSize: 12 }}>
                {Object.entries(props).map(([k, v]) => (
                  <div key={k} style={{ display: 'contents' }}>
                    <dt style={{ color: 'var(--text-secondary, #5c5a52)', overflowWrap: 'anywhere' }}>{k}</dt>
                    <dd style={{ margin: 0, fontWeight: 500, textAlign: 'right', overflowWrap: 'anywhere' }}>
                      {renderValue(v)}
                    </dd>
                  </div>
                ))}
              </dl>
            ) : (
              <div style={{ fontSize: 12 }}>{renderValue(props)}</div>
            )}
          </div>
        ))
      )}
    </div>
  )
}

export function BimInspectorPanel({
  versionId,
  selectedGlobalId,
  storeysById,
  lengthUnitScale,
  isHidden,
  onToggleHidden,
  onClearSelection,
}) {
  const cacheRef = useRef(new Map())
  const [state, setState] = useState({
    key: '',
    loading: false,
    error: '',
    detail: null,
  })

  const cacheKey = versionId && selectedGlobalId ? `${versionId}:${selectedGlobalId}` : ''

  useEffect(() => {
    if (!cacheKey) return undefined
    const cached = cacheRef.current.get(cacheKey)
    if (cached) {
      queueMicrotask(() => {
        setState({ key: cacheKey, loading: false, error: '', detail: cached })
      })
      return undefined
    }

    const controller = new AbortController()
    let active = true
    queueMicrotask(() => {
      if (active) setState({ key: cacheKey, loading: true, error: '', detail: null })
    })

    getBimElementDetail(versionId, selectedGlobalId, { signal: controller.signal })
      .then((detail) => {
        if (!active || controller.signal.aborted) return
        cacheRef.current.set(cacheKey, detail)
        setState({ key: cacheKey, loading: false, error: '', detail })
      })
      .catch((err) => {
        if (!active || err?.name === 'AbortError') return
        setState({
          key: cacheKey,
          loading: false,
          error: err?.message || 'Could not load element details.',
          detail: null,
        })
      })

    return () => {
      active = false
      controller.abort()
    }
  }, [cacheKey, versionId, selectedGlobalId])

  if (!selectedGlobalId) {
    return (
      <aside
        style={{
          padding: 14,
          borderRadius: 10,
          border: '1px solid var(--border-subtle, #e2e0d8)',
          background: 'var(--surface-muted, #faf9f6)',
          fontSize: 13,
          color: 'var(--text-secondary, #5c5a52)',
          height: 520,
          overflowY: 'auto',
        }}
      >
        <div style={{ fontWeight: 600, color: 'var(--text-primary, #1f1e1a)', marginBottom: 6 }}>
          Element Inspector
        </div>
        Click any 3D element or search result to inspect its IFC metadata, properties, and quantities.
      </aside>
    )
  }

  const current = state.key === cacheKey ? state : { loading: true, error: '', detail: null }
  const detail = current.detail
  const storeyName =
    detail?.storey_id && storeysById?.get(detail.storey_id)
      ? storeysById.get(detail.storey_id).name || storeysById.get(detail.storey_id).global_id
      : 'None / Unassigned'

  return (
    <aside
      style={{
        padding: 14,
        borderRadius: 10,
        border: '1px solid var(--border-subtle, #e2e0d8)',
        background: 'var(--surface-muted, #faf9f6)',
        fontSize: 13,
        height: 520,
        overflowY: 'auto',
      }}
    >
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, marginBottom: 10 }}>
        <strong>Element Inspector</strong>
        <Button variant="ghost" size="sm" onClick={onClearSelection}>
          Clear
        </Button>
      </div>

      {current.loading && <LoadingState label="Loading element details…" />}
      {current.error && <ErrorState message={current.error} />}

      {detail && (
        <>
          <div style={{ display: 'flex', gap: 8, marginBottom: 10 }}>
            <Button variant="secondary" size="sm" onClick={() => onToggleHidden(selectedGlobalId)}>
              {isHidden ? 'Show element' : 'Hide element'}
            </Button>
          </div>

          <dl style={{ margin: 0, display: 'grid', gridTemplateColumns: '92px 1fr', gap: '4px 8px', fontSize: 12 }}>
            <dt style={{ color: 'var(--text-secondary, #5c5a52)' }}>GlobalId</dt>
            <dd style={{ margin: 0, fontFamily: 'monospace', wordBreak: 'break-all' }}>{detail.global_id}</dd>
            <dt style={{ color: 'var(--text-secondary, #5c5a52)' }}>Class</dt>
            <dd style={{ margin: 0 }}>{detail.ifc_class}</dd>
            <dt style={{ color: 'var(--text-secondary, #5c5a52)' }}>Name</dt>
            <dd style={{ margin: 0 }}>{detail.name || '—'}</dd>
            <dt style={{ color: 'var(--text-secondary, #5c5a52)' }}>Tag</dt>
            <dd style={{ margin: 0, wordBreak: 'break-all' }}>{detail.tag || '—'}</dd>
            <dt style={{ color: 'var(--text-secondary, #5c5a52)' }}>Storey</dt>
            <dd style={{ margin: 0 }}>{storeyName}</dd>
            <dt style={{ color: 'var(--text-secondary, #5c5a52)' }}>Geometry</dt>
            <dd style={{ margin: 0 }}>{detail.has_geometry ? 'Available' : 'None'}</dd>
            {detail.bbox_json && (
              <>
                <dt style={{ color: 'var(--text-secondary, #5c5a52)' }}>Bounding box</dt>
                <dd style={{ margin: 0, fontFamily: 'monospace', fontSize: 11 }}>{JSON.stringify(detail.bbox_json)}</dd>
              </>
            )}
          </dl>

          <GroupedSets
            title="Property Sets (Psets)"
            sets={detail.properties_json}
            emptyLabel="No property sets recorded."
          />

          <GroupedSets
            title={
              lengthUnitScale != null
                ? `Quantity Sets (Qto · unit scale ${lengthUnitScale})`
                : 'Quantity Sets (Qto)'
            }
            sets={detail.quantities_json}
            emptyLabel="No quantity sets recorded."
          />
        </>
      )}
    </aside>
  )
}
