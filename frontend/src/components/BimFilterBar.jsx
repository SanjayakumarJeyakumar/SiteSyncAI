import { Button } from './ui.jsx'

export function BimFilterBar({
  storeys,
  ifcClasses,
  storeyId,
  ifcClass,
  query,
  matchCount,
  totalCount,
  hiddenCount,
  onStoreyChange,
  onClassChange,
  onQueryChange,
  onHideFiltered,
  onShowAll,
  onResetFilters,
  onResetCamera,
}) {
  return (
    <div
      style={{
        display: 'flex',
        flexWrap: 'wrap',
        gap: 8,
        alignItems: 'center',
        marginBottom: 12,
        padding: '10px 12px',
        borderRadius: 8,
        border: '1px solid var(--border-subtle, #e2e0d8)',
        background: 'var(--surface-muted, #faf9f6)',
        fontSize: 13,
      }}
    >
      <select
        aria-label="Filter by storey"
        value={storeyId}
        onChange={(e) => onStoreyChange(e.target.value)}
      >
        <option value="">All storeys</option>
        {storeys.map((s) => (
          <option key={s.id} value={s.id}>
            {s.name || s.global_id}
          </option>
        ))}
      </select>

      <select
        aria-label="Filter by IFC class"
        value={ifcClass}
        onChange={(e) => onClassChange(e.target.value)}
      >
        <option value="">All classes</option>
        {ifcClasses.map((cls) => (
          <option key={cls} value={cls}>
            {cls}
          </option>
        ))}
      </select>

      <input
        type="search"
        aria-label="Search elements by name, GlobalId, or tag"
        placeholder="Search name, GlobalId, tag…"
        value={query}
        onChange={(e) => onQueryChange(e.target.value)}
        style={{ minWidth: 180, flex: '1 1 180px' }}
      />

      <span style={{ fontSize: 12, color: 'var(--text-secondary, #5c5a52)' }}>
        {matchCount} / {totalCount} matching
        {hiddenCount > 0 ? ` · ${hiddenCount} hidden` : ''}
      </span>

      <Button variant="secondary" size="sm" onClick={onHideFiltered} disabled={matchCount === 0}>
        Hide filtered
      </Button>
      <Button variant="secondary" size="sm" onClick={onShowAll} disabled={hiddenCount === 0}>
        Show all
      </Button>
      <Button variant="ghost" size="sm" onClick={onResetFilters}>
        Reset filters
      </Button>
      <Button variant="secondary" size="sm" onClick={onResetCamera}>
        Reset camera
      </Button>
    </div>
  )
}
