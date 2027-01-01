import {
  AlertTriangle,
  ArrowRight,
  CalendarCheck,
  CalendarClock,
  Check,
  CheckCircle2,
  ContactRound,
  ExternalLink,
  Kanban,
  ListTodo,
  MessagesSquare,
  Plus,
  RefreshCw,
  Smartphone,
  TrendingUp,
  X,
} from 'lucide-react'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Cell, Pie, PieChart, ResponsiveContainer, Tooltip } from 'recharts'
import api from '../api'

const STATUS_COLORS = ['#ffb000', '#169a7d', '#146b7a', '#c74947', '#697386', '#1b2943']
const STAGE_ORDER = ['new', 'contacted', 'qualified', 'proposal', 'negotiation', 'won', 'lost']

const human = (value = '') => String(value).replaceAll('_', ' ').replace(/\b\w/g, (letter) => letter.toUpperCase())

const when = (value) => (
  value
    ? new Date(value).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Kolkata' })
    : 'Awaiting slot'
)

const shortDate = (value) => (
  value
    ? new Date(value).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', timeZone: 'Asia/Kolkata' })
    : ''
)

const money = (value, currency = 'INR', digits = 2) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return 'Managed in Meta'
  const symbol = currency === 'INR' ? '₹' : currency === 'USD' ? '$' : currency === 'EUR' ? '€' : `${currency} `
  return `${symbol}${Number(value).toLocaleString('en-IN', { minimumFractionDigits: digits, maximumFractionDigits: digits })}`
}

const formatInrCompact = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '₹0'
  return `₹${Number(value).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`
}

function normalizeStages(pipeline) {
  const raw = pipeline?.by_stage ?? pipeline?.stages
  if (Array.isArray(raw)) {
    return raw.map((item) => ({
      stage: item.stage || item.key || 'stage',
      label: item.label || human(item.stage || item.key || 'stage'),
      count: Number(item.count ?? item.deals ?? 0),
      value: Number(item.value_inr ?? item.total_value_inr ?? item.value ?? 0),
    }))
  }
  if (raw && typeof raw === 'object') {
    return Object.entries(raw)
      .map(([key, entry]) => ({
        stage: key,
        label: human(key),
        count: Number(typeof entry === 'object' ? (entry.count ?? 0) : entry),
        value: Number(typeof entry === 'object' ? (entry.value_inr ?? entry.value ?? 0) : 0),
      }))
      .sort((a, b) => {
        const ai = STAGE_ORDER.indexOf(a.stage)
        const bi = STAGE_ORDER.indexOf(b.stage)
        return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi)
      })
  }
  return []
}

function isTaskOverdue(task) {
  if (task.overdue === true) return true
  if (task.status === 'completed' || task.is_completed) return false
  const due = task.due_at || task.due_date
  if (!due) return false
  const dueTime = new Date(due).getTime()
  return !Number.isNaN(dueTime) && dueTime < Date.now()
}

function isTaskToday(task) {
  const due = task.due_at || task.due_date
  if (!due) return false
  const dueDate = new Date(due)
  if (Number.isNaN(dueDate.getTime())) return false
  const now = new Date()
  return dueDate.toDateString() === now.toDateString()
}

export default function Dashboard() {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [syncing, setSyncing] = useState(false)
  const [syncNotice, setSyncNotice] = useState('')
  const [justSynced, setJustSynced] = useState(false)
  const [tasks, setTasks] = useState([])
  const [completingIds, setCompletingIds] = useState({})
  const [showAddTask, setShowAddTask] = useState(false)
  const [newTaskTitle, setNewTaskTitle] = useState('')
  const [newTaskDue, setNewTaskDue] = useState('')
  const [creatingTask, setCreatingTask] = useState(false)
  const [taskError, setTaskError] = useState('')

  useEffect(() => {
    api.get('/api/dashboard/analytics')
      .then(({ data: payload }) => {
        setData(payload)
        setTasks(Array.isArray(payload?.pipeline?.upcoming_tasks) ? payload.pipeline.upcoming_tasks : [])
      })
      .catch(() => setError('Could not load dashboard data. Please refresh and try again.'))
  }, [])

  async function syncMetaBalance() {
    setSyncing(true)
    setSyncNotice('')
    try {
      const { data: billing } = await api.post('/api/settings/billing/sync')
      setData((current) => (current ? { ...current, billing } : current))
      setJustSynced(true)
      setSyncNotice('Meta balance & pricing synced.')
    } catch {
      setSyncNotice('Could not sync Meta billing right now.')
    } finally {
      setSyncing(false)
    }
  }

  async function toggleCompleteTask(task) {
    if (!task?.id || completingIds[task.id]) return
    const nextDone = !(task.status === 'completed' || task.is_completed)
    setCompletingIds((prev) => ({ ...prev, [task.id]: true }))
    setTaskError('')
    setTasks((prev) => prev.map((item) => (
      item.id === task.id
        ? { ...item, status: nextDone ? 'completed' : 'pending', is_completed: nextDone }
        : item
    )))
    try {
      await api.patch(`/api/tasks/${task.id}`, { status: nextDone ? 'completed' : 'pending' })
    } catch {
      setTasks((prev) => prev.map((item) => (item.id === task.id ? task : item)))
      setTaskError('Could not update task right now.')
    } finally {
      setCompletingIds((prev) => {
        const next = { ...prev }
        delete next[task.id]
        return next
      })
    }
  }

  async function createQuickTask(event) {
    event.preventDefault()
    const title = newTaskTitle.trim()
    if (!title) return
    setCreatingTask(true)
    setTaskError('')
    try {
      const payload = { title, ...(newTaskDue ? { due_at: new Date(`${newTaskDue}T10:00:00`).toISOString() } : {}) }
      const { data: created } = await api.post('/api/tasks', payload)
      setTasks((prev) => [created, ...prev])
      setNewTaskTitle('')
      setNewTaskDue('')
      setShowAddTask(false)
    } catch {
      setTaskError('Could not create task. You can also manage tasks inside Pipeline.')
    } finally {
      setCreatingTask(false)
    }
  }

  const pipeline = data?.pipeline || null
  const stageRows = normalizeStages(pipeline)
  const maxStageValue = Math.max(
    1,
    ...stageRows.map((row) => (row.value > 0 ? row.value : row.count)),
  )
  const openDealsCount = pipeline?.open_deals ?? pipeline?.open_count ?? pipeline?.active_deals
  const statusRows = data?.by_status || []
  const billing = data?.billing && typeof data.billing === 'object' && 'balance' in data.billing ? data.billing : null
  const currency = billing?.currency || 'INR'
  const alertLevel = billing?.balance?.alert_level
  const showBillingAlert = Boolean(billing && (alertLevel === 'critical' || alertLevel === 'warning'))
  const showSyncedStrip = Boolean(billing && justSynced && !showBillingAlert)

  const coexistence = data?.coexistence && typeof data.coexistence === 'object' ? data.coexistence : null
  const coexStatus = String(coexistence?.status || '').toLowerCase()
  const coexDisconnected = Boolean(coexistence && ['offboarded', 'disconnected'].includes(coexStatus))
  const coexKeepaliveWarn = Boolean(coexistence?.keepalive_warning)
  const showCoexBanner = coexDisconnected || coexKeepaliveWarn

  const pendingTaskCount = tasks.filter((item) => item.status !== 'completed' && !item.is_completed).length

  return (
    <>
      <PageTitle
        kicker="SALES · OVERVIEW"
        title="Sales overview"
        subtitle="Pipeline velocity, daily follow-ups, and incoming meeting requests."
        action={(
          <div className="page-actions">
            <Link className="secondary-button" to="/conversations">
              <MessagesSquare size={14} aria-hidden="true" />
              Inbox
            </Link>
            <Link className="primary-button" to="/pipeline?new=1">
              <Plus size={14} aria-hidden="true" />
              New Deal
            </Link>
          </div>
        )}
      />

      {error && <div className="alert error" role="alert">{error}</div>}

      {showCoexBanner && (
        <section className={`billing-banner ${coexDisconnected ? 'level-critical' : 'level-warning'}`} role="alert">
          <div className="billing-banner-copy">
            {coexDisconnected ? <AlertTriangle size={18} aria-hidden="true" /> : <Smartphone size={18} aria-hidden="true" />}
            <div>
              <strong>
                {coexDisconnected
                  ? `WhatsApp Coexistence ${human(coexStatus)}`
                  : 'Open WhatsApp Business Mobile App: 14-Day Keep-Alive Reminder'}
              </strong>
              <p>
                {coexDisconnected
                  ? `${coexistence.display_phone_number ? `${coexistence.display_phone_number} · ` : ''}Your Coexistence connection is ${coexStatus}. Reconnect in WhatsApp settings to restore mobile echoes and CRM sync.`
                  : `${coexistence.display_phone_number ? `${coexistence.display_phone_number} · ` : ''}No mobile app activity detected for ${coexistence.keepalive_days_idle ?? 10}+ days. Open the WhatsApp Business App before Meta auto-disconnects at 14 days.`}
              </p>
            </div>
          </div>
          <div className="billing-banner-actions">
            <Link className="secondary-button compact" to="/settings?tab=whatsapp">
              {coexDisconnected ? 'Reconnect WhatsApp' : 'View Coexistence Status'}
            </Link>
          </div>
        </section>
      )}

      {showBillingAlert && (
        <section className={`billing-banner level-${alertLevel}`} role={alertLevel === 'critical' ? 'alert' : 'status'}>
          <div className="billing-banner-copy">
            <AlertTriangle size={18} aria-hidden="true" />
            <div>
              <strong>
                {alertLevel === 'critical'
                  ? 'Recharge Meta WhatsApp Balance Immediately'
                  : 'Low WhatsApp Balance — Recharge Reminder'}
              </strong>
              <p>{billing.balance.recharge_message}</p>
              <div className="billing-inline-stats">
                <span>Available: <b>{money(billing.balance?.available, currency)}</b></span>
                {billing.costs?.cost_per_message != null && (
                  <span>Cost/msg: <b>{money(billing.costs.cost_per_message, currency, 3)}</b></span>
                )}
                {syncNotice && <span>{syncNotice}</span>}
              </div>
            </div>
          </div>
          <div className="billing-banner-actions">
            <button type="button" className="secondary-button compact" onClick={syncMetaBalance} disabled={syncing}>
              <RefreshCw size={13} className={syncing ? 'spin' : ''} aria-hidden="true" />
              {syncing ? 'Syncing…' : 'Sync Meta now'}
            </button>
            <Link className="secondary-button compact" to="/settings?tab=billing">Billing</Link>
            <a className="dark-button compact" href={billing.balance.meta_billing_url} target="_blank" rel="noopener noreferrer">
              Meta Billing Hub <ExternalLink size={13} aria-hidden="true" />
            </a>
          </div>
        </section>
      )}

      {showSyncedStrip && (
        <section className="billing-banner level-healthy" role="status">
          <div className="billing-banner-copy">
            <CheckCircle2 size={18} aria-hidden="true" />
            <div>
              <strong>Meta WhatsApp balance synced</strong>
              <div className="billing-inline-stats">
                <span>Available: <b>{money(billing.balance?.available, currency)}</b></span>
                {billing.costs?.cost_per_message != null && (
                  <span>Cost/msg: <b>{money(billing.costs.cost_per_message, currency, 3)}</b></span>
                )}
              </div>
            </div>
          </div>
          <div className="billing-banner-actions">
            <Link className="secondary-button compact" to="/settings?tab=billing">Billing settings</Link>
            <button
              type="button"
              className="icon-button"
              aria-label="Dismiss balance notice"
              onClick={() => setJustSynced(false)}
            >
              <X size={15} aria-hidden="true" />
            </button>
          </div>
        </section>
      )}

      {/* Top Executive Sales KPI Strip */}
      <section className="stat-strip" aria-label="Key sales metrics">
        <Link className="stat-strip-item" to="/pipeline">
          <span className="stat-strip-label"><Kanban size={13} aria-hidden="true" /> Open Pipeline</span>
          <strong>{formatInrCompact(pipeline?.open_value_inr ?? 0)}</strong>
          <small>
            {openDealsCount != null ? `${openDealsCount} active deals` : 'Active deal value'}
          </small>
        </Link>
        <Link className="stat-strip-item" to="/pipeline">
          <span className="stat-strip-label"><TrendingUp size={13} aria-hidden="true" /> Won Revenue</span>
          <strong>{formatInrCompact(pipeline?.won_value_inr ?? 0)}</strong>
          <small>Closed won total</small>
        </Link>
        <Link className="stat-strip-item" to="/crm">
          <span className="stat-strip-label"><ContactRound size={13} aria-hidden="true" /> CRM contacts</span>
          <strong>{data?.total_contacts ?? '—'}</strong>
          <small>Total directory</small>
        </Link>
        <Link className="stat-strip-item" to="/meetings">
          <span className="stat-strip-label"><MessagesSquare size={13} aria-hidden="true" /> Meeting requests</span>
          <strong>{data?.total_meetings ?? '—'}</strong>
          <small>All enquiries</small>
        </Link>
        <Link className="stat-strip-item" to="/meetings">
          <span className="stat-strip-label"><CalendarClock size={13} aria-hidden="true" /> Upcoming</span>
          <strong>{data?.upcoming_meetings ?? '—'}</strong>
          <small>Scheduled demos</small>
        </Link>
        <Link className="stat-strip-item" to="/meetings">
          <span className="stat-strip-label"><CalendarCheck size={13} aria-hidden="true" /> Today</span>
          <strong>{data?.today_meetings ?? '—'}</strong>
          <small>On calendar today</small>
        </Link>
      </section>

      {/* Action-First "My Day" 2-Column Grid */}
      <div className="my-day-grid">
        <section className="panel">
          <div className="panel-title">
            <div className="panel-title-block">
              <h2>Follow-up tasks {tasks.length > 0 && <span className="badge badge-neutral">{pendingTaskCount} open</span>}</h2>
              <p>Next commitments across active deals and prospects.</p>
            </div>
            <div className="page-actions">
              <button
                type="button"
                className="secondary-button compact"
                onClick={() => setShowAddTask((open) => !open)}
              >
                <Plus size={13} aria-hidden="true" />
                Add task
              </button>
              <Link className="panel-link" to="/pipeline">
                Pipeline <ArrowRight size={13} aria-hidden="true" />
              </Link>
            </div>
          </div>

          {taskError && <div className="alert error" role="alert">{taskError}</div>}

          {tasks.length > 0 ? (
            <div className="task-list">
              {tasks.map((task) => {
                const done = task.status === 'completed' || Boolean(task.is_completed)
                const overdue = !done && isTaskOverdue(task)
                const dueToday = !done && !overdue && isTaskToday(task)
                const targetUrl = task.deal_id
                  ? `/pipeline?deal=${task.deal_id}`
                  : task.contact_id
                    ? `/crm?contact=${task.contact_id}`
                    : '/pipeline'

                return (
                  <div className={`task-row ${done ? 'done' : ''}`} key={task.id}>
                    <button
                      type="button"
                      className={`task-check ${done ? 'checked' : ''}`}
                      aria-label={done ? `Mark ${task.title} incomplete` : `Complete ${task.title}`}
                      aria-pressed={done}
                      disabled={Boolean(completingIds[task.id])}
                      onClick={() => toggleCompleteTask(task)}
                    >
                      <Check size={12} aria-hidden="true" />
                    </button>
                    <div className="task-body">
                      <div className="task-title-line">
                        <strong>{task.title}</strong>
                        {overdue && <span className="badge badge-danger">Overdue</span>}
                        {dueToday && <span className="badge badge-warning">Today</span>}
                        {done && <span className="badge badge-success">Done</span>}
                      </div>
                      <div className="task-meta">
                        {(task.deal_title || task.contact_name) && (
                          <span>{[task.deal_title, task.contact_name].filter(Boolean).join(' · ')}</span>
                        )}
                        {(task.due_at || task.due_date) && (
                          <span>Due {shortDate(task.due_at || task.due_date)}</span>
                        )}
                      </div>
                    </div>
                    <Link className="task-link" to={targetUrl} aria-label={`Open ${task.title}`}>
                      <ArrowRight size={14} aria-hidden="true" />
                    </Link>
                  </div>
                )
              })}
            </div>
          ) : (
            <div className="empty-block">
              <div className="empty-icon-tile" aria-hidden="true">
                <ListTodo size={18} />
              </div>
              <strong>No pending follow-ups</strong>
              <p>Keep deals moving by scheduling your next call, quote review, or demo check-in.</p>
              <button
                type="button"
                className="secondary-button compact"
                onClick={() => setShowAddTask(true)}
              >
                <Plus size={13} aria-hidden="true" />
                Add first task
              </button>
            </div>
          )}

          {showAddTask && (
            <form className="quick-task-form" onSubmit={createQuickTask}>
              <input
                type="text"
                value={newTaskTitle}
                onChange={(event) => setNewTaskTitle(event.target.value)}
                placeholder="e.g. Send PowerMill 5-axis quote to Acme"
                aria-label="Task title"
                required
              />
              <input
                type="date"
                value={newTaskDue}
                onChange={(event) => setNewTaskDue(event.target.value)}
                aria-label="Due date"
              />
              <button type="submit" className="dark-button" disabled={creatingTask}>
                {creatingTask ? 'Saving…' : 'Save'}
              </button>
            </form>
          )}
        </section>

        <div className="my-day-col">
          <section className="panel">
            <div className="panel-title">
              <div className="panel-title-block">
                <h2>Pipeline by stage</h2>
                <p>Open and won value distributed across deal stages.</p>
              </div>
              <Link className="panel-link" to="/pipeline">
                Board <ArrowRight size={13} aria-hidden="true" />
              </Link>
            </div>

            {stageRows.length > 0 ? (
              <div className="stage-bars">
                {stageRows.map((row) => {
                  const metric = row.value > 0 ? row.value : row.count
                  const pct = Math.max(4, Math.round((metric / maxStageValue) * 100))
                  return (
                    <div className="stage-bar-row" key={row.stage}>
                      <div className="stage-bar-head">
                        <span className="stage-bar-label">
                          {row.label}
                          <span className="stage-bar-count">{row.count}</span>
                        </span>
                        <span className="stage-bar-value">{formatInrCompact(row.value)}</span>
                      </div>
                      <div className="stage-bar-track">
                        <div
                          className="stage-bar-fill"
                          style={{
                            width: `${pct}%`,
                            background: row.stage === 'won'
                              ? 'var(--jade-text)'
                              : row.stage === 'lost'
                                ? 'var(--rose-text)'
                                : 'var(--accent-base)',
                          }}
                        />
                      </div>
                    </div>
                  )
                })}
              </div>
            ) : (
              <div className="empty-block">
                <strong>No pipeline stages yet</strong>
                <p>Create your first deal in the Pipeline board to track stage conversion and revenue.</p>
                <Link className="secondary-button compact" to="/pipeline?new=1">Open Pipeline</Link>
              </div>
            )}
          </section>

          <section className="panel">
            <div className="panel-title">
              <div className="panel-title-block">
                <h2>Meeting requests by status</h2>
                <p>Current breakdown of scheduled and requested demos.</p>
              </div>
              <Link className="panel-link" to="/meetings">
                Meetings <ArrowRight size={13} aria-hidden="true" />
              </Link>
            </div>

            {statusRows.length > 0 ? (
              <>
                <ResponsiveContainer width="100%" height={180}>
                  <PieChart>
                    <Pie
                      data={statusRows}
                      dataKey="count"
                      nameKey="status"
                      innerRadius={46}
                      outerRadius={76}
                      paddingAngle={2}
                    >
                      {statusRows.map((_, index) => (
                        <Cell key={index} fill={STATUS_COLORS[index % STATUS_COLORS.length]} />
                      ))}
                    </Pie>
                    <Tooltip formatter={(value, name) => [value, human(name)]} />
                  </PieChart>
                </ResponsiveContainer>
                <Legend rows={statusRows} labelKey="status" />
              </>
            ) : (
              <ChartEmpty message="Meeting status totals will appear after the first request." />
            )}
          </section>
        </div>
      </div>

      {/* Recent Meeting Requests Hairline Table */}
      <section className="panel no-pad">
        <div className="panel-title" style={{ padding: '14px 16px 0' }}>
          <div className="panel-title-block">
            <h2>Recent meeting requests</h2>
            <p>Latest demo enquiries captured from WhatsApp and the booking form.</p>
          </div>
          <Link className="panel-link" to="/meetings">
            View all <ArrowRight size={13} aria-hidden="true" />
          </Link>
        </div>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Contact</th>
                <th>Interest</th>
                <th>Preferred time</th>
                <th>Source</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {(data?.recent_meetings || []).length > 0 ? (
                (data?.recent_meetings || []).map((item) => (
                  <tr key={item.id}>
                    <td>
                      <strong>{item.name}</strong>
                      <small>{item.company || item.phone}</small>
                    </td>
                    <td>{item.interest || 'General enquiry'}</td>
                    <td>{when(item.start_at)}</td>
                    <td>{human(item.source)}</td>
                    <td><Status value={item.status} /></td>
                  </tr>
                ))
              ) : (
                <tr>
                  <td colSpan={5} className="empty">No recent meeting requests yet.</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </>
  )
}

export function PageTitle({ kicker, title, subtitle, action }) {
  return (
    <header className="page-title">
      <div>
        {kicker && <span className="eyebrow">{kicker}</span>}
        <h1>{title}</h1>
        {subtitle && <p>{subtitle}</p>}
      </div>
      {action}
    </header>
  )
}

function ChartEmpty({ message }) {
  return <div className="chart-empty">{message}</div>
}

function Legend({ rows, labelKey }) {
  return (
    <div className="legend">
      {rows.map((row, index) => (
        <span key={row[labelKey]}>
          <i style={{ background: STATUS_COLORS[index % STATUS_COLORS.length] }} />
          {human(row[labelKey])} <b>{row.count}</b>
        </span>
      ))}
    </div>
  )
}

export function Status({ value }) {
  return <span className={`status status-${value}`}>{human(value)}</span>
}
