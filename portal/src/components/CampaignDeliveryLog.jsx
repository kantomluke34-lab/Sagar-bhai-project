import { Copy, Download } from 'lucide-react'
import { useState } from 'react'
import api from '../api'

export const deliveryPageSize = 50

function csvCell(value) {
  const text = String(value ?? '')
  const safe = /^[\s\uFEFF]*[=+@-]|^[\t\r\n]/.test(text) ? "'" + text : text
  return `"${safe.replaceAll('"', '""')}"`
}

export default function CampaignDeliveryLog({ detail, page, loadPage, setError, setNotice }) {
  const [exporting, setExporting] = useState(false)
  const runId = detail.delivery_run_id

  async function exportLog(copy) {
    if (!runId || exporting) return
    setExporting(true)
    setError('')
    try {
      const rows = []
      let more = true
      while (more) {
        const { data } = await api.get(`/api/campaigns/${detail.id}`, {
          params: { run_id: runId, delivery_limit: 100, delivery_offset: rows.length },
        })
        rows.push(...data.deliveries)
        more = data.has_more_deliveries && data.deliveries.length > 0
      }
      if (copy) {
        await navigator.clipboard.writeText(rows.map((row) => [
          row.phone, row.status, row.error,
        ].map((value) => String(value ?? '').replace(/[\t\r\n]/g, ' ')).join('\t')).join('\n'))
        setNotice('Delivery log copied.')
      } else {
        const csv = ['Name,Phone,Status,Error', ...rows.map((row) => [
          row.name, row.phone, row.status, row.error,
        ].map(csvCell).join(','))].join('\n')
        const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }))
        const link = document.createElement('a')
        link.href = url
        link.download = `campaign-${detail.id}-run-${runId}.csv`
        link.click()
        URL.revokeObjectURL(url)
      }
    } catch {
      setError(copy ? 'Could not copy the delivery log.' : 'Could not export the delivery log.')
    } finally {
      setExporting(false)
    }
  }

  return <>
    <div className="log-title">
      <h3>{detail.delivery_run_number ? `Run #${detail.delivery_run_number} delivery log` : 'Delivery log'}</h3>
      <span>
        <button className="secondary-button compact" disabled={!runId || exporting} onClick={() => exportLog(true)}><Copy size={14} />Copy</button>
        <button className="secondary-button compact" disabled={!runId || exporting} onClick={() => exportLog(false)}><Download size={14} />Export CSV</button>
      </span>
    </div>
    <div className="delivery-log">
      {detail.deliveries?.map((item) => <article key={item.id}>
        <span className={`delivery-dot ${item.status}`} />
        <div><strong>{item.name || item.phone}</strong><small>{item.phone} · {item.status}</small>{item.error && <em>{item.error}</em>}</div>
      </article>)}
      {!detail.deliveries?.length && <div className="empty">No delivery records for this run yet.</div>}
    </div>
    {(page > 0 || detail.has_more_deliveries) && <nav className="page-actions" aria-label="Delivery pages">
      <button className="secondary-button compact" disabled={page === 0} onClick={() => loadPage(runId, page - 1)}>Previous</button>
      <span>Page {page + 1}</span>
      <button className="secondary-button compact" disabled={!detail.has_more_deliveries} onClick={() => loadPage(runId, page + 1)}>Next</button>
    </nav>}
  </>
}
