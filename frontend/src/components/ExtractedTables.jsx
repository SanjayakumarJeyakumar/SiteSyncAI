import { dedupeLeadingHeaderRow, normalizeTablesPayload } from '../lib/documentViewer.js'
import { EmptyState } from './ui.jsx'

function formatCellValue(cell) {
  if (cell === null || cell === undefined) return ''
  if (typeof cell === 'object') return JSON.stringify(cell)
  return String(cell)
}

export function ExtractedTables({ page, emptyState }) {
  if (!page) {
    return (
      <EmptyState
        title={emptyState?.title || 'No page selected'}
        description={emptyState?.description || 'Select a processed page to inspect any extracted tables.'}
      />
    )
  }

  const tables = normalizeTablesPayload(page.tables_json)
  if (tables.length === 0) {
    return (
      <EmptyState
        title="No tables detected on this page."
        description={`No structured tables were extracted from ${page.unit_label || `Page ${page.page_number}`}.`}
      />
    )
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      {tables.map((table, idx) => {
        const headers = Array.isArray(table.headers) ? table.headers : []
        const rawRows = Array.isArray(table.rows) ? table.rows : []
        const rows = dedupeLeadingHeaderRow(headers, rawRows)
        const hasHeaders = headers.some((h) => String(h ?? '').trim() !== '')
        const hasRows = rows.length > 0

        return (
          <section key={idx} className="surface surface-pad">
            <div className="surface-head">
              <div>
                <h3>
                  Table {idx + 1}
                  {table.caption ? ` — ${String(table.caption)}` : ''}
                </h3>
                <p className="boq-mono">
                  {rows.length} row{rows.length === 1 ? '' : 's'}
                  {headers.length > 0 ? ` · ${headers.length} columns` : ''}
                </p>
              </div>
            </div>

            {!hasHeaders && !hasRows ? (
              <EmptyState title="Empty table" description="This extracted table contained no cells." />
            ) : (
              <div className="docs-table-wrap">
                <table className="docs-table">
                  {hasHeaders && (
                    <thead>
                      <tr>
                        {headers.map((h, ci) => (
                          <th key={ci}>{formatCellValue(h)}</th>
                        ))}
                      </tr>
                    </thead>
                  )}
                  {hasRows && (
                    <tbody>
                      {rows.map((row, ri) => {
                        const cells = Array.isArray(row) ? row : [row]
                        return (
                          <tr key={ri}>
                            {cells.map((cell, ci) => (
                              <td key={ci}>{formatCellValue(cell)}</td>
                            ))}
                          </tr>
                        )
                      })}
                    </tbody>
                  )}
                </table>
              </div>
            )}
          </section>
        )
      })}
    </div>
  )
}
