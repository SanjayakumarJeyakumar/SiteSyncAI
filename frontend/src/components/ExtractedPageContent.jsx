import {
  describeEmptyPageState,
  formatExtractionConfidenceDisplay,
} from '../lib/documentViewer.js'
import { EmptyState, StatusIndicator } from './ui.jsx'

export function ExtractedPageContent({
  page,
  outcomeCode,
  processingStatus,
  jobStatus,
  errorCode,
  attempts,
  maxAttempts,
}) {
  if (!page) {
    const empty = describeEmptyPageState({
      processingStatus,
      jobStatus,
      outcomeCode,
      errorCode,
      attempts,
      maxAttempts,
    })
    return <EmptyState title={empty.title} description={empty.description} />
  }

  const text = typeof page.raw_text === 'string' ? page.raw_text : ''
  const hasText = text.trim().length > 0
  const dimText =
    typeof page.page_width_pt === 'number' && typeof page.page_height_pt === 'number'
      ? `${page.page_width_pt.toFixed(1)} × ${page.page_height_pt.toFixed(1)} pt`
      : '—'

  return (
    <section className="surface surface-pad">
      <div className="surface-head">
        <div>
          <h3>
            Extracted Content — {page.unit_label || `Page ${page.page_number}`}
          </h3>
          <p>
            Untrusted extracted text rendered safely as plain text. OCR confidence reflects text recognition quality, not document classification confidence.
          </p>
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          <StatusIndicator tone="neutral">{page.extraction_method}</StatusIndicator>
          {page.orientation && (
            <StatusIndicator tone="neutral">{page.orientation}</StatusIndicator>
          )}
        </div>
      </div>

      <div className="docs-detail-grid">
        <div className="docs-meta-card">
          <div className="docs-meta-label">Page Number</div>
          <div className="docs-meta-value boq-mono">
            {page.page_number} ({page.unit_type})
          </div>
        </div>
        <div className="docs-meta-card">
          <div className="docs-meta-label">OCR Confidence (not classification)</div>
          <div className="docs-meta-value boq-mono">
            {formatExtractionConfidenceDisplay(page.extraction_method, page.extraction_confidence)}
          </div>
        </div>
        <div className="docs-meta-card">
          <div className="docs-meta-label">Dimensions</div>
          <div className="docs-meta-value boq-mono">{dimText}</div>
        </div>
        <div className="docs-meta-card">
          <div className="docs-meta-label">Vector Paths / Image Coverage</div>
          <div className="docs-meta-value boq-mono">
            {typeof page.vector_path_count === 'number' ? page.vector_path_count : '—'}
            {' / '}
            {typeof page.image_coverage === 'number'
              ? `${(page.image_coverage * 100).toFixed(1)}%`
              : '—'}
          </div>
        </div>
      </div>

      {hasText ? (
        <pre className="doc-raw-text">{text}</pre>
      ) : (
        <EmptyState
          title="No extractable text on this page"
          description="Extraction ran for this page, but no readable text was recovered."
        />
      )}
    </section>
  )
}
