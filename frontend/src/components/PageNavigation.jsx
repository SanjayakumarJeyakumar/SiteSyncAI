import { Button } from './ui.jsx'

export function PageNavigation({
  currentPage,
  totalPages,
  pageOptions = [],
  onChange,
  disabled = false,
}) {
  const safeTotal = Math.max(0, Number(totalPages) || 0)
  const safePage = safeTotal > 0 ? Math.min(Math.max(1, Number(currentPage) || 1), safeTotal) : 1
  const options =
    pageOptions.length > 0
      ? pageOptions
      : Array.from({ length: safeTotal }, (_, i) => ({ value: i + 1, label: `Page ${i + 1}` }))

  if (safeTotal === 0) return null

  return (
    <div className="doc-page-nav" role="navigation" aria-label="Document page navigation">
      <Button
        variant="secondary"
        size="sm"
        disabled={disabled || safePage <= 1}
        onClick={() => onChange?.(safePage - 1)}
      >
        Previous
      </Button>

      <label htmlFor="doc-page-select" className="doc-page-nav-label">
        Page
      </label>
      <select
        id="doc-page-select"
        className="doc-page-nav-select"
        value={safePage}
        disabled={disabled}
        onChange={(e) => onChange?.(Number(e.target.value))}
      >
        {options.map((opt) => (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        ))}
      </select>
      <span className="doc-page-nav-total boq-mono">of {safeTotal}</span>

      <Button
        variant="secondary"
        size="sm"
        disabled={disabled || safePage >= safeTotal}
        onClick={() => onChange?.(safePage + 1)}
      >
        Next
      </Button>
    </div>
  )
}
