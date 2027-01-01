import {
  Briefcase,
  Calendar,
  CheckSquare,
  Download,
  MessageSquare,
  Pencil,
  Plus,
  Save,
  Search,
  ShieldCheck,
  Upload,
  X,
} from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import api from '../api'
import useDebouncedValue from '../hooks/useDebouncedValue'
import { PageTitle } from './Dashboard'

const when = (value) => value ? new Date(value).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Kolkata' }) : '—'
const formatINR = (value) => {
  const amount = Number(value || 0)
  return Number.isFinite(amount) ? `₹${Math.round(amount).toLocaleString('en-IN')}` : '₹0'
}

const blank = {
  name: '',
  phone: '',
  email: '',
  company: '',
  designation: '',
  city: '',
  source: 'manual',
  lead_stage: 'new',
  assigned_to: '',
  notes: '',
}

const STAGES = [
  { key: 'new', label: 'New', badge: 'badge-neutral' },
  { key: 'qualified', label: 'Qualified', badge: 'badge-accent' },
  { key: 'proposal', label: 'Proposal', badge: 'badge-warning' },
  { key: 'won', label: 'Won', badge: 'badge-success' },
  { key: 'lost', label: 'Lost', badge: 'badge-danger' },
]

const PRODUCT_LINES = [
  'PowerMill',
  'Fusion CAM',
  'FeatureCAM',
  'PowerShape',
  'Post-Processor',
  'AMC / Renewal',
  'Training',
]

const TASK_TYPES = [
  { value: 'call', label: 'Call' },
  { value: 'whatsapp', label: 'WhatsApp' },
  { value: 'demo', label: 'Demo' },
  { value: 'quote', label: 'Send Quote' },
  { value: 'site_visit', label: 'Site Visit' },
  { value: 'renewal', label: 'Renewal' },
]

const errorMessage = (error, fallback) => {
  const detail = error.response?.data?.detail
  return Array.isArray(detail) ? detail.map((item) => item.msg).join('; ') : detail || fallback
}

const payloadFor = (item) => Object.fromEntries(Object.keys(blank).map((key) => [key, item?.[key] ?? blank[key]]))

function stageMeta(stage) {
  return STAGES.find((item) => item.key === stage) || { key: stage || 'new', label: stage || 'New', badge: 'badge-neutral' }
}

function consentMeta(status) {
  if (status === 'opted_in') return { label: 'Verified', badge: 'badge-success' }
  if (status === 'opted_out') return { label: 'Opted out', badge: 'badge-danger' }
  return { label: 'Unknown', badge: 'badge-neutral' }
}

export default function CRM() {
  const navigate = useNavigate()
  const [rows, setRows] = useState([])
  const [q, setQ] = useState('')
  const [stageFilter, setStageFilter] = useState('all')
  const [optedInOnly, setOptedInOnly] = useState(false)
  const [page, setPage] = useState(1)
  const [total, setTotal] = useState(0)

  const [selected, setSelected] = useState(null)
  const [draft, setDraft] = useState(null)
  const [drawerTab, setDrawerTab] = useState('overview')
  const [showConsentEditor, setShowConsentEditor] = useState(false)
  const [notesDraft, setNotesDraft] = useState('')
  const [showQuickDeal, setShowQuickDeal] = useState(false)
  const [showQuickTask, setShowQuickTask] = useState(false)
  const [quickDeal, setQuickDeal] = useState({ title: '', product_line: 'PowerMill', seat_count: 1, value_inr: '', stage: 'new' })
  const [quickTask, setQuickTask] = useState({ title: '', task_type: 'call', due_at: '', priority: 'medium' })

  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [importData, setImportData] = useState(null)
  const [importing, setImporting] = useState(false)
  const [columns, setColumns] = useState({})

  const debouncedQ = useDebouncedValue(q)
  const pageSize = 25

  async function load() {
    setLoading(true); setError('')
    try {
      const params = { q: debouncedQ, page, page_size: pageSize }
      if (optedInOnly) params.consent_status = 'opted_in'
      if (stageFilter !== 'all') params.lead_stage = stageFilter
      const { data } = await api.get('/api/crm/contacts', { params })
      const items = Array.isArray(data) ? data : (data?.items || [])
      setRows(items)
      setTotal(Array.isArray(data) ? items.length : (data?.total ?? items.length))
    } catch (err) {
      setError(errorMessage(err, 'Could not load contacts.'))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { load() }, [debouncedQ, page, optedInOnly, stageFilter])

  const visibleRows = useMemo(() => {
    return rows.filter((item) => {
      if (stageFilter !== 'all' && (item.lead_stage || 'new') !== stageFilter) return false
      if (optedInOnly && item.consent_status !== 'opted_in') return false
      return true
    })
  }, [rows, stageFilter, optedInOnly])

  async function open(id, keepState = false) {
    setError('')
    if (!keepState) setNotice('')
    try {
      const { data } = await api.get(`/api/crm/contacts/${id}`)
      setSelected(data)
      setNotesDraft(data?.notes || '')
      if (!keepState) {
        setDrawerTab('overview')
        setShowConsentEditor(false)
        setShowQuickDeal(false)
        setShowQuickTask(false)
      }
    } catch (err) {
      setError(errorMessage(err, 'Could not open contact.'))
    }
  }

  function closeDrawer() {
    setSelected(null)
    setDraft(null)
    setError('')
    setShowConsentEditor(false)
    setShowQuickDeal(false)
    setShowQuickTask(false)
  }

  async function saveContact(event) {
    event.preventDefault(); setBusy(true); setError('')
    try {
      if (selected) await api.put(`/api/crm/contacts/${selected.id}`, payloadFor(draft))
      else await api.post('/api/crm/contacts', payloadFor(draft))
      const id = selected?.id
      setDraft(null)
      setNotice('Contact saved.')
      if (id) await open(id, true)
      await load()
    } catch (err) {
      setError(errorMessage(err, 'Contact could not be saved.'))
    } finally {
      setBusy(false)
    }
  }

  async function saveInlineNotes(event) {
    event.preventDefault()
    if (!selected) return
    setBusy(true); setError(''); setNotice('')
    try {
      await api.put(`/api/crm/contacts/${selected.id}`, { ...payloadFor(selected), notes: notesDraft })
      setNotice('Notes saved.')
      await open(selected.id, true)
      await load()
    } catch (err) {
      setError(errorMessage(err, 'Could not save notes.'))
    } finally {
      setBusy(false)
    }
  }

  async function saveConsent(event) {
    event.preventDefault(); setBusy(true); setError(''); setNotice('')
    try {
      const { data } = await api.put(`/api/crm/contact-consent/${selected.id}`, {
        status: selected.consent_status,
        expected_phone: selected.phone,
        source: selected.consent_source || null,
        captured_at: selected.consent_captured_at
          ? new Date(`${String(selected.consent_captured_at).slice(0, 10)}T12:00:00+05:30`).toISOString()
          : null,
      })
      setSelected(data)
      setShowConsentEditor(false)
      setNotice('Consent saved.')
      await load()
    } catch (err) {
      setError(errorMessage(err, 'Consent could not be saved.'))
    } finally {
      setBusy(false)
    }
  }

  async function createContactDeal(event) {
    event.preventDefault()
    if (!selected || !quickDeal.title.trim()) return
    setBusy(true); setError(''); setNotice('')
    try {
      await api.post('/api/deals', {
        title: quickDeal.title.trim(),
        contact_id: selected.id,
        company: selected.company || null,
        product_line: quickDeal.product_line || 'PowerMill',
        seat_count: Math.max(1, Number(quickDeal.seat_count) || 1),
        value_inr: Number(quickDeal.value_inr) || 0,
        stage: quickDeal.stage || 'new',
        owner_name: selected.assigned_to || null,
      })
      setQuickDeal({ title: '', product_line: 'PowerMill', seat_count: 1, value_inr: '', stage: 'new' })
      setShowQuickDeal(false)
      setNotice('Deal created and linked to this contact.')
      await open(selected.id, true)
    } catch (err) {
      setError(errorMessage(err, 'Could not create deal.'))
    } finally {
      setBusy(false)
    }
  }

  async function createContactTask(event) {
    event.preventDefault()
    if (!selected || !quickTask.title.trim()) return
    setBusy(true); setError(''); setNotice('')
    try {
      await api.post('/api/tasks', {
        title: quickTask.title.trim(),
        task_type: quickTask.task_type || 'call',
        due_at: quickTask.due_at ? new Date(quickTask.due_at).toISOString() : null,
        priority: quickTask.priority || 'medium',
        assigned_to: selected.assigned_to || null,
        contact_id: selected.id,
      })
      setQuickTask({ title: '', task_type: 'call', due_at: '', priority: 'medium' })
      setShowQuickTask(false)
      setNotice('Follow-up task added.')
      await open(selected.id, true)
    } catch (err) {
      setError(errorMessage(err, 'Could not add follow-up task.'))
    } finally {
      setBusy(false)
    }
  }

  async function toggleContactTask(task) {
    const nextStatus = task.status === 'done' ? 'open' : 'done'
    setBusy(true); setError('')
    try {
      await api.patch(`/api/tasks/${task.id}`, { status: nextStatus })
      await open(selected.id, true)
    } catch (err) {
      setError(errorMessage(err, 'Could not update task.'))
    } finally {
      setBusy(false)
    }
  }

  async function exportContacts() {
    setBusy(true); setError('')
    try {
      const { data } = await api.get('/api/crm/contacts', { params: { q: debouncedQ } })
      const list = Array.isArray(data) ? data : (data?.items || [])
      const quote = (value) => `"${String(value ?? '').replaceAll('"', '""')}"`
      const csv = [
        'Name,Phone,Email,Company,City,Owner,Lead Stage,Consent',
        ...list.map((item) => [item.name, item.phone, item.email, item.company, item.city, item.assigned_to, item.lead_stage, item.consent_status].map(quote).join(',')),
      ].join('\n')
      const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }))
      const link = document.createElement('a'); link.href = url; link.download = 'mechman-crm-contacts.csv'; link.click(); URL.revokeObjectURL(url)
    } catch (err) {
      setError(errorMessage(err, 'Could not export contacts.'))
    } finally {
      setBusy(false)
    }
  }

  async function previewImport(event) {
    const file = event.target.files?.[0]; if (!file) return
    setBusy(true); setError('')
    try {
      const form = new FormData(); form.append('upload', file)
      const { data } = await api.post('/api/campaigns/import/preview', form)
      const find = (pattern) => data.columns.find((column) => pattern.test(column)) || ''
      setColumns({
        name: find(/^(name|full.?name|contact.?name)$/i),
        phone: data.phone_column || '',
        email: find(/^e-?mail$/i),
        company: find(/^(company|organisation|organization)$/i),
        city: find(/^city$/i),
        designation: find(/^(designation|job.?title)$/i),
      })
      setImportData(data)
    } catch (err) {
      setError(errorMessage(err, 'Could not read the file.'))
    } finally {
      setBusy(false)
    }
  }

  const mappedRows = importData && columns.name && columns.phone ? importData.rows.map((row, index) => {
    const name = String(row[columns.name] || '').trim()
    const digits = String(row[columns.phone] || '').replace(/\D/g, '')
    return {
      index: index + 2,
      valid: name.length >= 2 && name.length <= 160 && digits.length >= 8 && digits.length <= 15 && String(row[columns.email] || '').length <= 255 && String(row[columns.company] || '').length <= 200 && String(row[columns.city] || '').length <= 120 && String(row[columns.designation] || '').length <= 160,
      value: { name, phone: digits, email: row[columns.email] || '', company: row[columns.company] || '', city: row[columns.city] || '', designation: row[columns.designation] || '', lead_stage: 'new' },
    }
  }) : []

  async function importContacts() {
    const valid = mappedRows.filter((row) => row.valid).map((row) => row.value)
    if (!valid.length) { setError('Choose name and phone columns with at least one valid contact.'); return }
    setBusy(true); setError('')
    try {
      const { data } = await api.post('/api/crm/contacts/import', { rows: valid })
      setNotice(`Import complete: ${data.added} added, ${data.duplicates} duplicates skipped, ${mappedRows.length - valid.length} invalid rows skipped. Consent remains unknown.`)
      setImporting(false); setImportData(null); setPage(1); await load()
    } catch (err) {
      setError(errorMessage(err, 'Import failed.'))
    } finally {
      setBusy(false)
    }
  }

  const setField = (key) => (event) => setDraft((current) => ({ ...current, [key]: event.target.value }))
  const modalError = (selected || draft || importing) && error
  const hasFilters = stageFilter !== 'all' || optedInOnly || Boolean(q.trim())

  const selectedDeals = Array.isArray(selected?.deals) ? selected.deals : []
  const selectedTasks = Array.isArray(selected?.tasks) ? selected.tasks : []
  const selectedMeetings = Array.isArray(selected?.meetings) ? selected.meetings : []
  const selectedConsent = consentMeta(selected?.consent_status)

  return <>
    <PageTitle
      kicker="RELATIONSHIP PIPELINE"
      title="CRM contacts"
      subtitle="Manage accounts, owners, deal history, and WhatsApp consent in one place."
      action={
        <div className="page-actions">
          <button className="secondary-button" onClick={() => { setImporting(true); setError(''); setNotice('') }}>
            <Upload size={16} />Import
          </button>
          <button className="secondary-button" onClick={exportContacts} disabled={busy}>
            <Download size={16} />Export CSV
          </button>
          <button className="primary-button" onClick={() => { setSelected(null); setDraft({ ...blank }); setError(''); setNotice('') }}>
            <Plus size={16} />Add contact
          </button>
        </div>
      }
    />

    {error && !modalError && <div className="alert error" role="alert">{error}</div>}
    {notice && !selected && <div className="alert success">{notice}</div>}

    <label className="search wide-search">
      <Search size={17} />
      <input
        value={q}
        onChange={(event) => { setQ(event.target.value); setPage(1) }}
        placeholder="Search name, phone, email, or company…"
        aria-label="Search CRM contacts"
      />
    </label>

    <div className="filter-bar" role="group" aria-label="Filter contacts">
      <button
        type="button"
        className={`filter-chip ${stageFilter === 'all' ? 'active' : ''}`}
        onClick={() => { setStageFilter('all'); setPage(1) }}
      >
        All
      </button>
      {STAGES.map((stage) => (
        <button
          key={stage.key}
          type="button"
          className={`filter-chip ${stageFilter === stage.key ? 'active' : ''}`}
          onClick={() => { setStageFilter(stage.key); setPage(1) }}
        >
          {stage.label}
        </button>
      ))}
      <button
        type="button"
        className={`filter-chip ${optedInOnly ? 'active' : ''}`}
        onClick={() => { setOptedInOnly((current) => !current); setPage(1) }}
      >
        <ShieldCheck size={13} />
        Opted-in only
      </button>
      {hasFilters && (
        <button
          type="button"
          className="filter-clear"
          onClick={() => { setQ(''); setStageFilter('all'); setOptedInOnly(false); setPage(1) }}
        >
          Clear filters
        </button>
      )}
    </div>

    <section className="panel no-pad crm-table">
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Contact</th>
              <th>Company</th>
              <th>Stage</th>
              <th>Owner</th>
              <th>WhatsApp</th>
              <th>Meetings</th>
              <th>Last activity</th>
            </tr>
          </thead>
          <tbody>
            {visibleRows.map((item) => {
              const stage = stageMeta(item.lead_stage)
              const consent = consentMeta(item.consent_status)
              return (
                <tr key={item.id} className="clickable" onClick={() => open(item.id)}>
                  <td>
                    <strong>{item.name}</strong>
                    <small>{item.phone}{item.email ? ` · ${item.email}` : ''}</small>
                  </td>
                  <td>
                    {item.company || '—'}
                    <small>{item.designation || item.city || ''}</small>
                  </td>
                  <td>
                    <span className={`badge ${stage.badge}`}>{stage.label}</span>
                  </td>
                  <td>{item.assigned_to || <span className="muted">Unassigned</span>}</td>
                  <td>
                    <span className={`badge ${consent.badge}`}>{consent.label}</span>
                  </td>
                  <td>{item.meeting_count ?? 0}</td>
                  <td>{when(item.last_activity)}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
        {loading ? <div className="empty">Loading contacts…</div> : !visibleRows.length && <div className="empty">No contacts match this search.</div>}
      </div>
      <div className="pagination">
        <span>{total ? `${(page - 1) * pageSize + 1}–${Math.min(page * pageSize, total)} of ${total}` : '0 contacts'}</span>
        <button className="secondary-button compact" disabled={page <= 1 || loading} onClick={() => setPage((value) => value - 1)}>Previous</button>
        <button className="secondary-button compact" disabled={page * pageSize >= total || loading} onClick={() => setPage((value) => value + 1)}>Next</button>
      </div>
    </section>

    {(selected || draft) && (
      <div className="drawer-backdrop" onClick={closeDrawer}>
        <aside className="drawer" onClick={(event) => event.stopPropagation()}>
          <button className="drawer-close" aria-label="Close contact details" onClick={closeDrawer}><X /></button>
          <span className="eyebrow">{selected ? `CRM CONTACT #${selected.id}` : 'NEW CONTACT'}</span>
          <h2>{selected?.name || 'Add contact'}</h2>
          {modalError && <div className="alert error" role="alert">{error}</div>}
          {notice && <div className="alert success">{notice}</div>}

          {draft ? (
            <form className="template-form" onSubmit={saveContact}>
              <div className="detail-grid">
                <label>Name<input required minLength="2" value={draft.name} onChange={setField('name')} /></label>
                <label>Phone<input required value={draft.phone} onChange={setField('phone')} placeholder="Country code + number" /></label>
              </div>
              <div className="detail-grid">
                <label>Email<input type="email" value={draft.email || ''} onChange={setField('email')} /></label>
                <label>Company<input value={draft.company || ''} onChange={setField('company')} /></label>
              </div>
              <div className="detail-grid">
                <label>Designation<input value={draft.designation || ''} onChange={setField('designation')} /></label>
                <label>City<input value={draft.city || ''} onChange={setField('city')} /></label>
              </div>
              <div className="detail-grid">
                <label>Owner<input value={draft.assigned_to || ''} onChange={setField('assigned_to')} placeholder="Sales rep name" /></label>
                <label>
                  Stage
                  <select value={draft.lead_stage} onChange={setField('lead_stage')}>
                    {STAGES.map((stage) => <option key={stage.key} value={stage.key}>{stage.label}</option>)}
                  </select>
                </label>
              </div>
              <label>Source<input value={draft.source || ''} onChange={setField('source')} placeholder="How this contact found you" /></label>
              <label>
                Notes
                <textarea rows="3" value={draft.notes || ''} onChange={setField('notes')} placeholder="Machine shop details, CAM interest, follow-up context…" />
              </label>
              <div className="page-actions">
                <button className="primary-button" disabled={busy}>Save contact</button>
                {selected && <button type="button" className="secondary-button" onClick={() => setDraft(null)}>Cancel</button>}
              </div>
            </form>
          ) : (
            <>
              <p className="muted" style={{ marginBottom: 12 }}>
                {selected.phone} · {selected.email || 'No email'}
                {selected.company ? ` · ${selected.company}` : ''}
              </p>

              <div className="page-actions" style={{ marginBottom: 16 }}>
                <button
                  type="button"
                  className="primary-button compact"
                  onClick={() => navigate(selected.conversation_id ? `/conversations?id=${selected.conversation_id}` : '/conversations')}
                >
                  <MessageSquare size={14} />
                  Open WhatsApp Chat
                </button>
                <button
                  type="button"
                  className="secondary-button compact"
                  onClick={() => { setDrawerTab('deals'); setShowQuickDeal(true); setShowQuickTask(false) }}
                >
                  <Plus size={14} />
                  Create Deal
                </button>
                <button
                  type="button"
                  className="secondary-button compact"
                  onClick={() => { setDrawerTab('deals'); setShowQuickTask(true); setShowQuickDeal(false) }}
                >
                  <Plus size={14} />
                  Add Task
                </button>
                <button
                  type="button"
                  className="secondary-button compact"
                  onClick={() => setDraft(payloadFor(selected))}
                >
                  <Pencil size={14} />
                  Edit contact
                </button>
              </div>

              <div className="folder-tabs" role="tablist" aria-label="Contact 360 sections">
                <button
                  type="button"
                  role="tab"
                  aria-selected={drawerTab === 'overview'}
                  className={`folder-tab ${drawerTab === 'overview' ? 'active' : ''}`}
                  onClick={() => setDrawerTab('overview')}
                >
                  Overview &amp; Notes
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={drawerTab === 'deals'}
                  className={`folder-tab ${drawerTab === 'deals' ? 'active' : ''}`}
                  onClick={() => setDrawerTab('deals')}
                >
                  Deals &amp; Tasks
                  {(selectedDeals.length + selectedTasks.length) > 0 && (
                    <span className="badge badge-neutral">{selectedDeals.length + selectedTasks.length}</span>
                  )}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={drawerTab === 'meetings'}
                  className={`folder-tab ${drawerTab === 'meetings' ? 'active' : ''}`}
                  onClick={() => setDrawerTab('meetings')}
                >
                  Meetings
                  {selectedMeetings.length > 0 && (
                    <span className="badge badge-neutral">{selectedMeetings.length}</span>
                  )}
                </button>
              </div>

              <div className="folder-panel">
                {drawerTab === 'overview' && (
                  <div style={{ display: 'grid', gap: 14 }}>
                    <div className="contact-card" style={{ margin: 0 }}>
                      <div><span>Company</span><strong>{selected.company || '—'}</strong></div>
                      <div><span>Designation</span><strong>{selected.designation || '—'}</strong></div>
                      <div><span>City</span><strong>{selected.city || '—'}</strong></div>
                      <div><span>Owner</span><strong>{selected.assigned_to || 'Unassigned'}</strong></div>
                      <div>
                        <span>Stage</span>
                        <div><span className={`badge ${stageMeta(selected.lead_stage).badge}`}>{stageMeta(selected.lead_stage).label}</span></div>
                      </div>
                      <div><span>Source</span><strong>{selected.source || '—'}</strong></div>
                    </div>

                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 10,
                        flexWrap: 'wrap',
                        padding: '10px 12px',
                        border: '1px solid var(--line)',
                        borderRadius: 10,
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                        <span style={{ fontSize: 12, fontWeight: 600 }}>WhatsApp Opt-In:</span>
                        <span className={`badge ${selectedConsent.badge}`}>{selectedConsent.label}</span>
                        {selected.consent_source && (
                          <small className="muted">
                            {selected.consent_source}
                            {selected.consent_captured_at ? ` · ${String(selected.consent_captured_at).slice(0, 10)}` : ''}
                          </small>
                        )}
                      </div>
                      <button
                        type="button"
                        className="secondary-button compact"
                        onClick={() => setShowConsentEditor((current) => !current)}
                      >
                        {showConsentEditor ? 'Hide consent' : 'Manage consent'}
                      </button>
                    </div>

                    {showConsentEditor && (
                      <form className="consent-editor" style={{ margin: 0 }} onSubmit={saveConsent}>
                        <div className="detail-grid" style={{ margin: 0 }}>
                          <label>
                            Status
                            <select
                              value={selected.consent_status || 'unknown'}
                              onChange={(event) => setSelected({ ...selected, consent_status: event.target.value })}
                            >
                              <option value="unknown">Unknown</option>
                              <option value="opted_in">Opted in</option>
                              <option value="opted_out">Opted out</option>
                            </select>
                          </label>
                          <label>
                            Source
                            <input
                              required={selected.consent_status === 'opted_in'}
                              value={selected.consent_source || ''}
                              onChange={(event) => setSelected({ ...selected, consent_source: event.target.value })}
                              placeholder="Website form"
                            />
                          </label>
                          <label>
                            Captured on
                            <input
                              required={selected.consent_status === 'opted_in'}
                              type="date"
                              value={selected.consent_captured_at ? String(selected.consent_captured_at).slice(0, 10) : ''}
                              onChange={(event) => setSelected({ ...selected, consent_captured_at: event.target.value })}
                            />
                          </label>
                        </div>
                        <button className="secondary-button compact" disabled={busy}>
                          <Save size={14} />Save consent
                        </button>
                      </form>
                    )}

                    <form onSubmit={saveInlineNotes} style={{ display: 'grid', gap: 8 }}>
                      <label>
                        Notes
                        <textarea
                          rows="4"
                          value={notesDraft}
                          onChange={(event) => setNotesDraft(event.target.value)}
                          placeholder="Add account notes, machine shop setup, decision makers, or next steps…"
                        />
                      </label>
                      <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                        <button type="submit" className="secondary-button compact" disabled={busy || notesDraft === (selected.notes || '')}>
                          <Save size={14} />Save notes
                        </button>
                      </div>
                    </form>
                  </div>
                )}

                {drawerTab === 'deals' && (
                  <div style={{ display: 'grid', gap: 18 }}>
                    <section style={{ display: 'grid', gap: 10 }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                        <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 14 }}>
                          <Briefcase size={15} />Deals ({selectedDeals.length})
                        </strong>
                        <button
                          type="button"
                          className="secondary-button compact"
                          onClick={() => setShowQuickDeal((current) => !current)}
                        >
                          <Plus size={14} />{showQuickDeal ? 'Cancel' : 'Create Deal'}
                        </button>
                      </div>

                      {showQuickDeal && (
                        <form onSubmit={createContactDeal} style={{ display: 'grid', gap: 10, padding: 12, border: '1px solid var(--line)', borderRadius: 10 }}>
                          <label>
                            Deal title
                            <input
                              required
                              value={quickDeal.title}
                              onChange={(event) => setQuickDeal((current) => ({ ...current, title: event.target.value }))}
                              placeholder={`e.g., ${selected.company || selected.name} — PowerMill`}
                            />
                          </label>
                          <div className="detail-grid" style={{ margin: 0 }}>
                            <label>
                              Product line
                              <select
                                value={quickDeal.product_line}
                                onChange={(event) => setQuickDeal((current) => ({ ...current, product_line: event.target.value }))}
                              >
                                {PRODUCT_LINES.map((line) => <option key={line} value={line}>{line}</option>)}
                              </select>
                            </label>
                            <label>
                              Value (₹)
                              <input
                                type="number"
                                min="0"
                                step="1000"
                                value={quickDeal.value_inr}
                                onChange={(event) => setQuickDeal((current) => ({ ...current, value_inr: event.target.value }))}
                                placeholder="350000"
                              />
                            </label>
                          </div>
                          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                            <button type="submit" className="primary-button compact" disabled={busy || !quickDeal.title.trim()}>
                              Save Deal
                            </button>
                          </div>
                        </form>
                      )}

                      {selectedDeals.length ? (
                        <div className="meeting-list">
                          {selectedDeals.map((deal) => (
                            <article key={deal.id} style={{ cursor: 'pointer' }} onClick={() => navigate('/pipeline')}>
                              <div>
                                <strong>{deal.title}</strong>
                                <strong style={{ fontVariantNumeric: 'tabular-nums' }}>{formatINR(deal.value_inr)}</strong>
                              </div>
                              <small>
                                {deal.product_line || 'CAM'}
                                {deal.seat_count ? ` · ${deal.seat_count} seats` : ''}
                                {' · '}
                                <span className={`badge ${stageMeta(deal.stage).badge}`}>{deal.stage}</span>
                              </small>
                            </article>
                          ))}
                        </div>
                      ) : (
                        <p className="muted" style={{ margin: 0, fontSize: 13 }}>No deals linked to this contact yet.</p>
                      )}
                    </section>

                    <section style={{ display: 'grid', gap: 10, paddingTop: 14, borderTop: '1px solid var(--line)' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                        <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 14 }}>
                          <CheckSquare size={15} />Follow-Up Tasks ({selectedTasks.filter((t) => t.status !== 'done').length} open)
                        </strong>
                        <button
                          type="button"
                          className="secondary-button compact"
                          onClick={() => setShowQuickTask((current) => !current)}
                        >
                          <Plus size={14} />{showQuickTask ? 'Cancel' : 'Add Task'}
                        </button>
                      </div>

                      {showQuickTask && (
                        <form onSubmit={createContactTask} style={{ display: 'grid', gap: 10, padding: 12, border: '1px solid var(--line)', borderRadius: 10 }}>
                          <label>
                            Task title
                            <input
                              required
                              value={quickTask.title}
                              onChange={(event) => setQuickTask((current) => ({ ...current, title: event.target.value }))}
                              placeholder="e.g., Follow up on CAM trial license"
                            />
                          </label>
                          <div className="detail-grid" style={{ margin: 0 }}>
                            <label>
                              Type
                              <select
                                value={quickTask.task_type}
                                onChange={(event) => setQuickTask((current) => ({ ...current, task_type: event.target.value }))}
                              >
                                {TASK_TYPES.map((type) => <option key={type.value} value={type.value}>{type.label}</option>)}
                              </select>
                            </label>
                            <label>
                              Due date
                              <input
                                type="datetime-local"
                                value={quickTask.due_at}
                                onChange={(event) => setQuickTask((current) => ({ ...current, due_at: event.target.value }))}
                              />
                            </label>
                          </div>
                          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                            <button type="submit" className="primary-button compact" disabled={busy || !quickTask.title.trim()}>
                              Save Task
                            </button>
                          </div>
                        </form>
                      )}

                      {selectedTasks.length ? (
                        <div style={{ display: 'grid', gap: 8 }}>
                          {selectedTasks.map((task) => (
                            <label
                              key={task.id}
                              style={{
                                display: 'flex',
                                alignItems: 'center',
                                gap: 10,
                                padding: '9px 11px',
                                border: '1px solid var(--line)',
                                borderRadius: 9,
                                cursor: 'pointer',
                              }}
                            >
                              <input
                                type="checkbox"
                                checked={task.status === 'done'}
                                disabled={busy}
                                style={{ width: 17, height: 17, minHeight: 17 }}
                                onChange={() => toggleContactTask(task)}
                              />
                              <span style={{ display: 'grid', gap: 2 }}>
                                <strong style={task.status === 'done' ? { textDecoration: 'line-through', color: 'var(--muted)' } : undefined}>
                                  {task.title}
                                </strong>
                                <small className="muted">
                                  {(task.task_type || 'call').replaceAll('_', ' ')} · {task.due_at ? when(task.due_at) : 'No due date'}
                                </small>
                              </span>
                            </label>
                          ))}
                        </div>
                      ) : (
                        <p className="muted" style={{ margin: 0, fontSize: 13 }}>No follow-up tasks scheduled yet.</p>
                      )}
                    </section>
                  </div>
                )}

                {drawerTab === 'meetings' && (
                  <div className="meeting-list">
                    {selectedMeetings.length ? selectedMeetings.map((meeting) => (
                      <article key={meeting.id}>
                        <div>
                          <strong>{meeting.interest || 'General enquiry'}</strong>
                          <span><Calendar size={12} style={{ marginRight: 4, verticalAlign: -2 }} />{when(meeting.start_at)}</span>
                        </div>
                        <p>{meeting.purpose}</p>
                        <small>{meeting.status} · {meeting.source}</small>
                      </article>
                    )) : (
                      <p className="muted" style={{ margin: 0, fontSize: 13 }}>No meetings booked for this contact yet.</p>
                    )}
                  </div>
                )}
              </div>
            </>
          )}
        </aside>
      </div>
    )}

    {importing && (
      <div className="drawer-backdrop" onClick={() => { setImporting(false); setError('') }}>
        <aside className="drawer" onClick={(event) => event.stopPropagation()}>
          <button className="drawer-close" aria-label="Close import" onClick={() => { setImporting(false); setError('') }}><X /></button>
          <h2>Import contacts</h2>
          <p>Upload a CSV or Excel file with headings. Existing phone numbers are skipped. Import does not grant WhatsApp consent.</p>
          {modalError && <div className="alert error" role="alert">{error}</div>}
          <label className="upload-zone">
            <span><strong>Choose CSV or Excel file</strong></span>
            <small className="muted">.csv, .xls, .xlsx, or .xlsm with header row</small>
            <input type="file" accept=".csv,.xls,.xlsx,.xlsm" onChange={previewImport} />
          </label>
          {importData && (
            <>
              <p>{importData.row_count} rows found. Choose the matching columns.</p>
              <div className="detail-grid">
                {['name', 'phone', 'email', 'company', 'city', 'designation'].map((key) => (
                  <label key={key}>
                    {key}{['name', 'phone'].includes(key) ? ' *' : ''}
                    <select value={columns[key] || ''} onChange={(event) => setColumns({ ...columns, [key]: event.target.value })}>
                      <option value="">{['name', 'phone'].includes(key) ? 'Choose column' : 'Skip'}</option>
                      {importData.columns.map((column) => <option key={column}>{column}</option>)}
                    </select>
                  </label>
                ))}
              </div>
              <p>{mappedRows.filter((row) => row.valid).length} valid rows; {mappedRows.filter((row) => !row.valid).length} invalid rows will be skipped.</p>
              {mappedRows.some((row) => !row.valid) && (
                <p className="muted">Check rows: {mappedRows.filter((row) => !row.valid).slice(0, 20).map((row) => row.index).join(', ')}</p>
              )}
              <button className="primary-button" disabled={busy || !columns.name || !columns.phone} onClick={importContacts}>
                Import valid contacts
              </button>
            </>
          )}
        </aside>
      </div>
    )}
  </>
}
