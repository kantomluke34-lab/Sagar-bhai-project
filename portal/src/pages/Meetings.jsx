import { CalendarDays, CheckCircle2, Clock3, Filter, LayoutList, Search, Table2, UserX, X } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import api from '../api'
import ConfirmDialog from '../components/ConfirmDialog'
import Hint from '../components/Hint'
import SelectField from '../components/SelectField'
import useDebouncedValue from '../hooks/useDebouncedValue'
import { PageTitle, Status } from './Dashboard'

const statuses = ['requested', 'confirmed', 'scheduled', 'completed', 'no_show', 'cancelled']
const statusChips = [
  { value: '', label: 'All' },
  { value: 'requested', label: 'Requested' },
  { value: 'confirmed', label: 'Confirmed' },
  { value: 'scheduled', label: 'Scheduled' },
  { value: 'completed', label: 'Completed' },
  { value: 'no_show', label: 'No-Show' },
  { value: 'cancelled', label: 'Cancelled' },
]
const stages = ['new', 'qualified', 'proposal', 'won', 'lost']

const detailDraft = (item) => ({
  ...item,
  lead_stage: item.contact_lead_stage ?? item.lead_stage,
  start_input: localInput(item.start_at),
  end_input: localInput(item.end_at),
})

const when = (value) => value ? new Date(value).toLocaleString('en-IN', {
  dateStyle: 'medium',
  timeStyle: 'short',
  timeZone: 'Asia/Kolkata',
}) : '—'

const timeOnly = (value) => value ? new Date(value).toLocaleTimeString('en-IN', {
  hour: 'numeric',
  minute: '2-digit',
  timeZone: 'Asia/Kolkata',
}) : ''

const istDateKey = (value) => value
  ? new Date(value).toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })
  : 'unscheduled'

const istDateLabel = (value) => value
  ? new Date(value).toLocaleDateString('en-IN', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    timeZone: 'Asia/Kolkata',
  })
  : 'Unscheduled'

const localInput = (value) => value ? new Date(value).toLocaleString('sv-SE', { timeZone: 'Asia/Kolkata' }).slice(0, 16).replace(' ', 'T') : ''

const detailMessage = (error) => {
  const detail = error.response?.data?.detail
  return Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not save the meeting. Please try again.'
}

export default function Meetings() {
  const [rows, setRows] = useState([])
  const [q, setQ] = useState('')
  const [status, setStatus] = useState('')
  const [view, setView] = useState('table')
  const [selected, setSelected] = useState(null)
  const [draft, setDraft] = useState(null)
  const [completeTarget, setCompleteTarget] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [newMeeting, setNewMeeting] = useState(null)
  const debouncedQ = useDebouncedValue(q)

  async function load() {
    setLoading(true); setError('')
    try {
      const { data } = await api.get('/api/meetings', { params: { q: debouncedQ, status } })
      setRows(Array.isArray(data) ? data : [])
    } catch {
      setError('Could not load meetings. Please try again.')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { load() }, [debouncedQ, status])

  const agendaGroups = useMemo(() => {
    const groups = new Map()
    for (const item of rows) {
      const key = istDateKey(item.start_at)
      if (!groups.has(key)) {
        groups.set(key, { key, label: istDateLabel(item.start_at), items: [] })
      }
      groups.get(key).items.push(item)
    }
    return Array.from(groups.values())
  }, [rows])

  async function open(id) {
    setError(''); setNotice('')
    try {
      const { data } = await api.get(`/api/meetings/${id}`)
      setSelected(data)
      setDraft(detailDraft(data))
    } catch {
      setError('Could not open this meeting. Please try again.')
    }
  }

  async function save(changes) {
    setBusy(true); setError(''); setNotice('')
    try {
      const { data } = await api.patch(`/api/meetings/${selected.id}`, changes)
      setSelected(data)
      setDraft(detailDraft(data))
      setNotice('Meeting saved.')
      await load()
    } catch (err) {
      setError(detailMessage(err))
    } finally {
      setBusy(false)
    }
  }

  async function confirmCompleteMeeting() {
    if (!completeTarget) return
    const item = completeTarget
    setBusy(true); setError(''); setNotice('')
    try {
      const { data } = await api.patch(`/api/meetings/${item.id}`, { status: 'completed' })
      if (selected?.id === item.id) {
        setSelected(data)
        setDraft(detailDraft(data))
      }
      setCompleteTarget(null)
      setNotice('Meeting marked complete.')
      await load()
    } catch (err) {
      const message = detailMessage(err)
      setError(message)
      throw new Error(message)
    } finally {
      setBusy(false)
    }
  }

  async function markNoShow(item) {
    setBusy(true); setError(''); setNotice('')
    try {
      const { data } = await api.patch(`/api/meetings/${item.id}`, { status: 'no_show' })
      if (selected?.id === item.id) {
        setSelected(data)
        setDraft(detailDraft(data))
      }
      setNotice('Meeting marked as no-show.')
      await load()
    } catch (err) {
      setError(detailMessage(err))
    } finally {
      setBusy(false)
    }
  }

  function submit(event) {
    event.preventDefault()
    if (!draft.start_input || !draft.end_input || draft.end_input <= draft.start_input) {
      setError('End time must be after the start time.'); return
    }
    const original = detailDraft(selected)
    const changes = {}
    for (const key of ['status', 'meeting_mode', 'assigned_to', 'notes']) {
      if ((draft[key] || '') !== (original[key] || '')) changes[key] = draft[key] || ''
    }
    if (draft.start_input !== original.start_input) changes.start_at = `${draft.start_input}:00+05:30`
    if (draft.end_input !== original.end_input) changes.end_at = `${draft.end_input}:00+05:30`
    if (draft.lead_stage !== original.lead_stage) {
      changes.lead_stage = draft.lead_stage
      changes.expected_contact_lead_stage = original.lead_stage
    }
    if (Object.keys(changes).length) save(changes)
  }

  const set = (key) => (event) => setDraft((current) => ({ ...current, [key]: event.target.value }))

  async function createMeeting(event) {
    event.preventDefault(); setBusy(true); setError('')
    try {
      if (newMeeting.end_input <= newMeeting.start_input) throw new Error('End time must be after start time.')
      const { start_input, end_input, ...values } = newMeeting
      await api.post('/api/meetings', {
        ...values,
        start_at: `${start_input}:00+05:30`,
        end_at: `${end_input}:00+05:30`,
      })
      setNewMeeting(null); setNotice('Meeting added.'); await load()
    } catch (err) {
      setError(err.response ? detailMessage(err) : err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <PageTitle
        kicker="SCHEDULE & HISTORY"
        title="Meetings"
        subtitle="Review requests, switch between table and daily agenda views, and record call outcomes."
        action={(
          <div className="page-actions">
            <button
              className="primary-button compact"
              onClick={() => {
                setError('')
                setNewMeeting({
                  name: '',
                  phone: '',
                  email: '',
                  company: '',
                  interest: '',
                  purpose: '',
                  meeting_mode: 'Phone call',
                  start_input: '',
                  end_input: '',
                  status: 'scheduled',
                  lead_stage: 'new',
                })
              }}
            >
              Add meeting
            </button>
            <a className="secondary-button compact" href="/book" target="_blank" rel="noreferrer">
              Open booking form
            </a>
          </div>
        )}
      />

      {error && !selected && !newMeeting && <div className="alert error" role="alert">{error}</div>}
      {notice && !selected && !newMeeting && <div className="alert success" role="status">{notice}</div>}

      <div className="filter-row" style={{ flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between' }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 10, flex: '1 1 360px' }}>
          <label className="search" style={{ minWidth: 240 }}>
            <Search size={17} />
            <input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Search name, phone, company, requirement…"
              aria-label="Search meetings"
            />
          </label>
          <div className="filter-select">
            <Filter size={16} />
            <SelectField
              value={status}
              onChange={setStatus}
              aria-label="Filter by status"
              options={[
                { value: '', label: 'All statuses' },
                ...statuses.map((item) => ({ value: item, label: item.replaceAll('_', ' ') })),
              ]}
            />
          </div>
        </div>

        <div className="filter-bar" role="group" aria-label="Meeting view mode">
          <button
            type="button"
            className={view === 'table' ? 'filter-chip active' : 'filter-chip'}
            aria-pressed={view === 'table'}
            onClick={() => setView('table')}
          >
            <Table2 size={14} /> Table
          </button>
          <button
            type="button"
            className={view === 'agenda' ? 'filter-chip active' : 'filter-chip'}
            aria-pressed={view === 'agenda'}
            onClick={() => setView('agenda')}
          >
            <LayoutList size={14} /> Agenda
          </button>
        </div>
      </div>

      <div className="filter-bar" role="group" aria-label="Quick status filters" style={{ marginBottom: 14 }}>
        {statusChips.map((chip) => (
          <button
            key={chip.value || 'all'}
            type="button"
            aria-pressed={status === chip.value}
            className={status === chip.value ? 'filter-chip active' : 'filter-chip'}
            onClick={() => setStatus(chip.value)}
          >
            {chip.label}
          </button>
        ))}
      </div>

      {view === 'table' ? (
        <section className="panel no-pad">
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Contact</th>
                  <th>Requirement</th>
                  <th>Date &amp; time</th>
                  <th>Mode</th>
                  <th>Stage</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((item) => (
                  <tr key={item.id} className="clickable" onClick={() => open(item.id)}>
                    <td>
                      <strong>{item.name}</strong>
                      <small>{item.phone} · {item.company || '—'}</small>
                    </td>
                    <td>
                      <strong>{item.interest || 'General enquiry'}</strong>
                      <small className="truncate">{item.purpose}</small>
                    </td>
                    <td>{when(item.start_at)}</td>
                    <td>{item.meeting_mode}</td>
                    <td><span className="stage">{item.lead_stage}</span></td>
                    <td><Status value={item.status} /></td>
                    <td onClick={(event) => event.stopPropagation()}>
                      {item.status !== 'completed' ? (
                        <Hint label="Set this meeting's status to completed">
                          <button
                            type="button"
                            className="secondary-button compact table-action"
                            disabled={busy}
                            onClick={() => setCompleteTarget(item)}
                          >
                            <CheckCircle2 size={15} />Complete
                          </button>
                        </Hint>
                      ) : <span className="muted">—</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {loading
              ? <div className="empty">Loading meetings…</div>
              : !rows.length && <div className="empty">No meeting requests match these filters.</div>}
          </div>
        </section>
      ) : (
        loading ? (
          <section className="panel empty">Loading meetings…</section>
        ) : agendaGroups.length ? (
          <div style={{ display: 'grid', gap: 14 }}>
            {agendaGroups.map((group) => (
              <section key={group.key} className="panel" style={{ marginBottom: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, paddingBottom: 10, borderBottom: '1px solid var(--line)' }}>
                  <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                    <CalendarDays size={16} />
                    <h2 style={{ margin: 0, fontSize: 15 }}>{group.label}</h2>
                  </div>
                  <span className="badge badge-neutral">
                    {group.items.length} {group.items.length === 1 ? 'meeting' : 'meetings'}
                  </span>
                </div>
                <div className="meeting-list">
                  {group.items.map((item) => (
                    <article
                      key={item.id}
                      onClick={() => open(item.id)}
                      style={{ cursor: 'pointer', display: 'grid', gap: 8 }}
                    >
                      <div style={{ alignItems: 'center', flexWrap: 'wrap' }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                          <span className="badge badge-accent">
                            <Clock3 size={12} /> {timeOnly(item.start_at)}{item.end_at ? ` – ${timeOnly(item.end_at)}` : ''}
                          </span>
                          <strong>{item.name}</strong>
                          <small>{item.phone}{item.company ? ` · ${item.company}` : ''}</small>
                        </div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }} onClick={(e) => e.stopPropagation()}>
                          <span className="stage">{item.lead_stage}</span>
                          <Status value={item.status} />
                          {item.status !== 'completed' && (
                            <button
                              type="button"
                              className="secondary-button compact"
                              disabled={busy}
                              onClick={() => setCompleteTarget(item)}
                            >
                              <CheckCircle2 size={14} /> Complete
                            </button>
                          )}
                        </div>
                      </div>
                      <div style={{ alignItems: 'center', flexWrap: 'wrap' }}>
                        <span><strong>{item.interest || 'General enquiry'}</strong>{item.purpose ? ` — ${item.purpose}` : ''}</span>
                        <small>{item.meeting_mode}{item.assigned_to ? ` · Assigned to ${item.assigned_to}` : ''}</small>
                      </div>
                    </article>
                  ))}
                </div>
              </section>
            ))}
          </div>
        ) : (
          <section className="panel empty">No meeting requests match these filters.</section>
        )
      )}

      {selected && draft && (
        <div className="drawer-backdrop" onClick={() => { setSelected(null); setDraft(null) }}>
          <aside className="drawer" onClick={(e) => e.stopPropagation()}>
            <button
              type="button"
              className="drawer-close"
              aria-label="Close meeting details"
              onClick={() => { setSelected(null); setDraft(null) }}
            >
              <X />
            </button>
            <span className="eyebrow">REQUEST #{selected.id}</span>
            <h2>{selected.name}</h2>
            <p className="muted">{selected.company || 'No company'} · {selected.phone}</p>
            <p className="muted">Meeting status tracks the call. Changing the CRM stage updates this contact.</p>
            {error && <div className="alert error" role="alert">{error}</div>}
            {notice && <div className="alert success" role="status">{notice}</div>}
            <form onSubmit={submit}>
              <div className="detail-grid">
                <label>
                  Status
                  <SelectField
                    value={draft.status}
                    onChange={(value) => setDraft((current) => ({ ...current, status: value }))}
                    aria-label="Meeting status"
                    options={statuses.map((item) => ({ value: item, label: item.replaceAll('_', ' ') }))}
                  />
                </label>
                <label>
                  CRM stage
                  <SelectField
                    value={draft.lead_stage}
                    onChange={(value) => setDraft((current) => ({ ...current, lead_stage: value }))}
                    aria-label="CRM stage"
                    options={stages}
                  />
                </label>
                <label>
                  Start (IST)
                  <input type="datetime-local" required value={draft.start_input} onChange={set('start_input')} />
                </label>
                <label>
                  End (IST)
                  <input type="datetime-local" required value={draft.end_input} onChange={set('end_input')} />
                </label>
                <label className="span-2">
                  Meeting mode
                  <input value={draft.meeting_mode || ''} onChange={set('meeting_mode')} />
                </label>
                <div className="span-2">
                  <span>Interest</span>
                  <strong>{selected.interest || 'General enquiry'}</strong>
                </div>
                <div className="span-2">
                  <span>Requirement</span>
                  <p>{selected.purpose}</p>
                </div>
                <label className="span-2">
                  Assigned to
                  <input value={draft.assigned_to || ''} onChange={set('assigned_to')} placeholder="Enter a team member's name" />
                </label>
                <label className="span-2">
                  Internal notes
                  <textarea rows="4" value={draft.notes || ''} onChange={set('notes')} />
                </label>
              </div>
              <div className="page-actions">
                <button className="primary-button" disabled={busy}>{busy ? 'Saving…' : 'Save changes'}</button>
                {selected.status !== 'completed' && (
                  <button
                    type="button"
                    className="secondary-button"
                    disabled={busy}
                    onClick={() => setCompleteTarget(selected)}
                  >
                    <CheckCircle2 size={15} /> Mark complete
                  </button>
                )}
                {selected.status !== 'no_show' && (
                  <button
                    type="button"
                    className="secondary-button"
                    disabled={busy}
                    onClick={() => markNoShow(selected)}
                  >
                    <UserX size={15} /> No-Show
                  </button>
                )}
              </div>
            </form>
            <h3 className="history-title">Activity history</h3>
            <div className="timeline">
              {(selected.history || []).map((event) => (
                <div key={event.id}>
                  <i />
                  <p>
                    <strong>{event.action.replaceAll('_', ' ')}</strong>
                    <span>{event.old_value ? `${event.old_value} → ` : ''}{event.new_value}</span>
                    <small>{event.changed_by} · {when(event.created_at)}</small>
                  </p>
                </div>
              ))}
            </div>
          </aside>
        </div>
      )}

      {newMeeting && (
        <div className="drawer-backdrop" onClick={() => setNewMeeting(null)}>
          <aside className="drawer" onClick={(event) => event.stopPropagation()}>
            <button
              type="button"
              className="drawer-close"
              aria-label="Close new meeting"
              onClick={() => setNewMeeting(null)}
            >
              <X />
            </button>
            <h2>Add a meeting</h2>
            <p>Record an existing appointment or a completed call. Times are in India time.</p>
            {error && <div className="alert error" role="alert">{error}</div>}
            <form className="template-form" onSubmit={createMeeting}>
              {[
                ['name', 'Contact name'],
                ['phone', 'Phone number'],
                ['email', 'Email'],
                ['company', 'Company'],
                ['interest', 'Interest'],
                ['purpose', 'Requirement'],
                ['meeting_mode', 'Meeting mode'],
              ].map(([key, label]) => (
                <label key={key}>
                  {label}
                  <input
                    required={['name', 'phone'].includes(key)}
                    type={key === 'email' ? 'email' : 'text'}
                    value={newMeeting[key]}
                    onChange={(event) => setNewMeeting({ ...newMeeting, [key]: event.target.value })}
                  />
                </label>
              ))}
              <label>
                Start (IST)
                <input
                  required
                  type="datetime-local"
                  value={newMeeting.start_input}
                  onChange={(event) => setNewMeeting({ ...newMeeting, start_input: event.target.value })}
                />
              </label>
              <label>
                End (IST)
                <input
                  required
                  type="datetime-local"
                  value={newMeeting.end_input}
                  onChange={(event) => setNewMeeting({ ...newMeeting, end_input: event.target.value })}
                />
              </label>
              <label>
                Status
                <select value={newMeeting.status} onChange={(event) => setNewMeeting({ ...newMeeting, status: event.target.value })}>
                  {statuses.map((item) => <option key={item}>{item}</option>)}
                </select>
              </label>
              <label>
                CRM stage for a new contact
                <select value={newMeeting.lead_stage} onChange={(event) => setNewMeeting({ ...newMeeting, lead_stage: event.target.value })}>
                  {stages.map((item) => <option key={item}>{item}</option>)}
                </select>
              </label>
              <button className="primary-button" disabled={busy}>{busy ? 'Saving…' : 'Add meeting'}</button>
            </form>
          </aside>
        </div>
      )}

      <ConfirmDialog
        open={Boolean(completeTarget)}
        onOpenChange={(open) => { if (!open && !busy) setCompleteTarget(null) }}
        title="Mark meeting complete?"
        description={completeTarget ? `Mark ${completeTarget.name}'s meeting as complete?` : ''}
        confirmLabel="Mark complete"
        busy={busy}
        onConfirm={confirmCompleteMeeting}
      />
    </>
  )
}
