import {
  AlertTriangle,
  Bot,
  Briefcase,
  Building2,
  Calendar,
  CheckSquare,
  Clock3,
  ExternalLink,
  FileText,
  Headphones,
  History,
  Loader2,
  MapPin,
  PanelRight,
  Play,
  Plus,
  RefreshCw,
  Save,
  Search,
  Send,
  ShieldAlert,
  Smartphone,
  UserRound,
  X,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import api from '../api'
import Hint from '../components/Hint'
import SelectField from '../components/SelectField'
import useDebouncedValue from '../hooks/useDebouncedValue'
import { PageTitle } from './Dashboard'

const first = (...values) => values.find((value) => value !== undefined && value !== null && value !== '')
const when = (value) => value ? new Date(value).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Kolkata' }) : 'No activity yet'
const formatINR = (value) => {
  const amount = Number(value || 0)
  return Number.isFinite(amount) ? `₹${Math.round(amount).toLocaleString('en-IN')}` : '₹0'
}
const person = (row = {}) => first(row.contact_name, row.profile_name, row.name, row.phone, row.wa_id, 'Unknown contact')
const phone = (row = {}) => first(row.phone, row.wa_id, row.contact_phone, '—')
const preview = (row = {}) => first(row.last_message, row.last_message_text, row.preview, row.message, 'No messages yet')
const isHuman = (row = {}) => Boolean(first(row.is_taken_over, row.human_takeover, row.is_manual, row.mode === 'human', row.control_mode === 'human'))
const messageText = (message = {}) => first(message.text, message.body, message.content, message.message, '')
const incoming = (message = {}) => first(message.direction, message.type) === 'inbound' || message.is_inbound === true || message.from_customer === true

const LEAD_STAGES = [
  { key: 'new', label: 'New' },
  { key: 'qualified', label: 'Qualified' },
  { key: 'proposal', label: 'Proposal' },
  { key: 'won', label: 'Won' },
  { key: 'lost', label: 'Lost' },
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

function parseMeta(raw) {
  if (!raw) return {}
  if (typeof raw === 'object') return raw
  if (typeof raw === 'string') {
    try {
      const parsed = JSON.parse(raw)
      return parsed && typeof parsed === 'object' ? parsed : {}
    } catch {
      return {}
    }
  }
  return {}
}

function templateVarCount(template) {
  return Math.max(0, ...[...(template?.body?.matchAll(/\{\{(\d+)\}\}/g) || [])].map((item) => Number(item[1])))
}

function formatRemainingWindow(seconds) {
  const safe = Math.max(0, Math.floor(seconds))
  if (safe < 60) return '<1m'
  const hours = Math.floor(safe / 3600)
  const minutes = Math.floor((safe % 3600) / 60)
  if (hours > 0) return `${hours}h ${minutes}m`
  return `${minutes}m`
}

function isRowWindowOpen(row, nowMs) {
  if (row?.service_window_open === true) return true
  if (row?.service_window_open === false) return false
  if (row?.service_window_expires_at) {
    return new Date(row.service_window_expires_at).getTime() > nowMs
  }
  if (row?.last_inbound_at) {
    return (nowMs - new Date(row.last_inbound_at).getTime()) < 24 * 3600 * 1000
  }
  return false
}

function normalizeDetail(data) {
  const fetchedAt = Date.now()
  if (data?.conversation) {
    return {
      ...data.conversation,
      service_window_open: first(data.service_window_open, data.conversation.service_window_open),
      service_window_expires_at: first(data.service_window_expires_at, data.conversation.service_window_expires_at),
      service_window_remaining_seconds: first(data.service_window_remaining_seconds, data.conversation.service_window_remaining_seconds),
      connection_mode: first(data.connection_mode, data.conversation.connection_mode),
      default_reopen_template_id: first(data.default_reopen_template_id, data.conversation.default_reopen_template_id),
      default_reopen_template_parameters: first(data.default_reopen_template_parameters, data.conversation.default_reopen_template_parameters),
      contact: first(data.contact, data.conversation.contact),
      deals: data.deals || data.conversation.deals || [],
      tasks: data.tasks || data.conversation.tasks || [],
      meetings: data.meetings || data.conversation.meetings || [],
      messages: data.messages || data.conversation.messages || [],
      _fetchedAt: fetchedAt,
    }
  }
  return {
    ...data,
    contact: data?.contact || null,
    deals: Array.isArray(data?.deals) ? data.deals : [],
    tasks: Array.isArray(data?.tasks) ? data.tasks : [],
    meetings: Array.isArray(data?.meetings) ? data.meetings : [],
    messages: data?.messages || [],
    _fetchedAt: fetchedAt,
  }
}

const pendingSendKey = 'mechman-pending-inbox-send'
const pageSize = 50

function mergeMessages(earlier, current) {
  return [...new Map([...earlier, ...current].map((message) => [message.id, message])).values()]
}

function contactPayload(contact, overrides = {}) {
  return {
    name: contact.name || '',
    phone: contact.phone || '',
    email: contact.email || '',
    company: contact.company || '',
    designation: contact.designation || '',
    city: contact.city || '',
    source: contact.source || 'manual',
    lead_stage: contact.lead_stage || 'new',
    assigned_to: contact.assigned_to || '',
    notes: contact.notes || '',
    ...overrides,
  }
}

export default function Conversations() {
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const urlConversationId = searchParams.get('id')

  const [rows, setRows] = useState([])
  const [q, setQ] = useState('')
  const debouncedQ = useDebouncedValue(q)
  const [quickFilter, setQuickFilter] = useState('all')
  const [page, setPage] = useState(0)
  const [selected, setSelected] = useState(null)
  const [showContextRail, setShowContextRail] = useState(() => (typeof window === 'undefined' ? true : window.innerWidth > 1320))
  const [reply, setReply] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [railBusy, setRailBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [templates, setTemplates] = useState([])
  const [templateId, setTemplateId] = useState('')
  const [parameters, setParameters] = useState([])
  const [publishedFlows, setPublishedFlows] = useState([])
  const [selectedFlowId, setSelectedFlowId] = useState('')
  const [flowBusy, setFlowBusy] = useState(false)
  const [hasMore, setHasMore] = useState(false)
  const [nowMs, setNowMs] = useState(() => Date.now())

  const [notesDraft, setNotesDraft] = useState('')
  const [showNewDealForm, setShowNewDealForm] = useState(false)
  const [newDeal, setNewDeal] = useState({ title: '', product_line: 'PowerMill', value_inr: '', stage: 'new' })
  const [newTaskTitle, setNewTaskTitle] = useState('')

  const activeSend = useRef(false)
  const previousSend = useRef(null)
  const openRequest = useRef(0)
  const listRequest = useRef(0)
  const openedFromUrl = useRef(null)

  async function load(silent = false) {
    if (silent && (page || document.hidden)) return
    const request = ++listRequest.current
    if (!silent) { setLoading(true); setError('') }
    try {
      const { data } = await api.get('/api/conversations', {
        params: { q: debouncedQ, limit: pageSize + 1, offset: page * pageSize },
      })
      if (listRequest.current === request) setRows(Array.isArray(data) ? data : data?.items || data?.conversations || [])
    } catch (requestError) {
      if (listRequest.current === request) setError(requestError.response?.data?.detail || 'Could not load WhatsApp conversations.')
    } finally { if (listRequest.current === request) setLoading(false) }
  }

  useEffect(() => { load() }, [debouncedQ, page])
  useEffect(() => {
    api.get('/api/templates')
      .then(({ data }) => setTemplates(Array.isArray(data) ? data.filter((item) => item.status === 'APPROVED' && !['IMAGE', 'VIDEO', 'DOCUMENT'].includes(item.header_format)) : []))
      .catch(() => {})
    api.get('/api/dm-flows')
      .then(({ data }) => {
        if (!Array.isArray(data)) return
        const eligible = data.filter((flow) => flow && flow.id && flow.name && String(flow.status || '').toLowerCase() === 'published')
        setPublishedFlows(eligible)
      })
      .catch(() => {})
  }, [])

  useEffect(() => {
    if (urlConversationId && openedFromUrl.current !== urlConversationId) {
      openedFromUrl.current = urlConversationId
      open(Number(urlConversationId) || urlConversationId)
    }
  }, [urlConversationId])

  useEffect(() => { const timer = window.setInterval(() => load(true), 10000); return () => window.clearInterval(timer) }, [debouncedQ, page])
  useEffect(() => {
    const tick = window.setInterval(() => setNowMs(Date.now()), 30000)
    return () => window.clearInterval(tick)
  }, [])
  useEffect(() => {
    if (!selected?.id) return undefined
    const id = selected.id
    const timer = window.setInterval(() => !document.hidden && api.get(`/api/conversations/${id}`).then(({ data }) => {
      setSelected((current) => {
        if (current?.id !== id) return current
        const latest = normalizeDetail(data)
        const byId = new Map([...current.messages, ...latest.messages].map((message) => [message.id, message]))
        return { ...current, ...latest, messages: [...byId.values()].sort((a, b) => new Date(a.occurred_at) - new Date(b.occurred_at)) }
      })
    }).catch(() => {}), 10000)
    return () => window.clearInterval(timer)
  }, [selected?.id])

  async function open(id, keepNotice = false) {
    const request = ++openRequest.current
    setError('')
    if (!keepNotice) setNotice('')
    try {
      const { data } = await api.get(`/api/conversations/${id}`)
      if (openRequest.current !== request) return
      const normalized = normalizeDetail(data)
      if (selected?.id !== normalized.id) {
        setReply('')
        setShowNewDealForm(false)
        setNewTaskTitle('')
      }
      setSelected(normalized)
      setNotesDraft(normalized.contact?.notes || '')
      setNowMs(Date.now())
      setHasMore(Boolean(data.has_more_messages))
      setTemplateId('')
      setParameters([])
    } catch (requestError) {
      if (openRequest.current === request) setError(requestError.response?.data?.detail || 'Could not open this conversation.')
    }
  }

  async function loadOlder() {
    const id = selected.id
    const oldest = selected.messages[0]?.id
    const request = openRequest.current
    if (!oldest) return
    setBusy(true); setError('')
    try {
      const { data } = await api.get(`/api/conversations/${id}`, { params: { before_id: oldest } })
      if (openRequest.current !== request) return
      setSelected((current) => current?.id === id ? { ...current, messages: mergeMessages(data.messages, current.messages) } : current)
      setHasMore(Boolean(data.has_more_messages))
    } catch { setError('Could not load older messages.') }
    finally { setBusy(false) }
  }

  async function changeControl(action) {
    setBusy(true); setError(''); setNotice('')
    try {
      const { data } = await api.post(`/api/conversations/${selected.id}/${action}`)
      setSelected((current) => ({
        ...current,
        ...data,
        is_taken_over: action === 'take-over',
        human_takeover: action === 'take-over',
        control_mode: action === 'take-over' ? 'human' : 'bot',
      }))
      await Promise.all([open(selected.id), load()])
    } catch (requestError) { setError(requestError.response?.data?.detail || 'Could not change conversation control.') }
    finally { setBusy(false) }
  }

  async function triggerDmFlow() {
    if (!selected?.id || !selectedFlowId || flowBusy) return
    setFlowBusy(true); setError(''); setNotice('')
    try {
      const { data } = await api.post(`/api/conversations/${selected.id}/trigger-flow`, {
        flow_id: Number(selectedFlowId),
      })
      setNotice(`Started DM flow: ${data?.flow_name || `#${selectedFlowId}`}.`)
      await Promise.all([open(selected.id, true), load()])
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not trigger DM flow.')
    } finally {
      setFlowBusy(false)
    }
  }

  function selectTemplateById(id, presetParams = null) {
    const template = templates.find((item) => String(item.id) === String(id))
    const count = templateVarCount(template)
    setTemplateId(id ? String(id) : '')
    if (!id) {
      setParameters([])
      return
    }
    const contactName = person(selected)
    const filled = Array.from({ length: count }, (_, index) => {
      const raw = Array.isArray(presetParams) ? presetParams[index] : ''
      if (!raw) return ''
      if (raw === '{{name}}' || raw === 'name') return contactName !== 'Unknown contact' ? contactName : ''
      return String(raw)
    })
    setParameters(filled)
  }

  function reopenWithTemplateShortcut() {
    const defaultId = selected?.default_reopen_template_id
    const defaultTpl = defaultId ? templates.find((item) => Number(item.id) === Number(defaultId)) : null
    if (defaultTpl) {
      selectTemplateById(String(defaultTpl.id), selected?.default_reopen_template_parameters)
      return
    }
    if (templates.length > 0) {
      selectTemplateById(String(templates[0].id))
      return
    }
    setError('No approved text templates are available yet. Create or sync a template first.')
  }

  function openInWhatsAppApp() {
    const digits = String(phone(selected)).replace(/\D/g, '')
    if (!digits) {
      setError('No valid phone number found for this contact.')
      return
    }
    const query = reply.trim() ? `?text=${encodeURIComponent(reply.trim())}` : ''
    window.open(`https://wa.me/${digits}${query}`, '_blank', 'noopener,noreferrer')
  }

  async function send(event) {
    event.preventDefault()
    if (!selected || activeSend.current || (!templateId && !reply.trim())) return
    if (!templateId && selected.service_window_open === false) return
    const conversationId = selected.id
    const payload = {
      text: templateId ? null : reply.trim(),
      template_id: templateId ? Number(templateId) : null,
      parameters: templateId ? parameters : [],
    }
    activeSend.current = true
    setBusy(true); setError(''); setNotice('')
    try {
      const request = JSON.stringify({ conversationId, payload })
      const fingerprint = crypto.subtle
        ? Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(request)))).join(',')
        : null
      let previous = previousSend.current
      if (fingerprint && previous?.request !== request) {
        try {
          const saved = JSON.parse(sessionStorage.getItem(pendingSendKey))
          if (saved?.fingerprint === fingerprint) previous = { request, key: saved.key }
        } catch {
          // Keep the active request protected if browser storage is unavailable.
        }
      }
      previousSend.current = previous?.request === request ? previous : { request, key: crypto.randomUUID() }
      if (fingerprint) {
        try { sessionStorage.setItem(pendingSendKey, JSON.stringify({ fingerprint, key: previousSend.current.key })) } catch {}
      }
      await api.post(`/api/conversations/${conversationId}/messages`, payload, {
        headers: { 'Idempotency-Key': previousSend.current.key },
      })
      previousSend.current = null
      try { sessionStorage.removeItem(pendingSendKey) } catch {}
      setReply(''); await open(conversationId); await load()
    } catch (requestError) { setError(requestError.response?.data?.detail || 'Message could not be sent.') }
    finally { activeSend.current = false; setBusy(false) }
  }

  async function updateContactStage(nextStage) {
    if (!selected?.contact?.id) return
    setRailBusy(true); setError(''); setNotice('')
    try {
      await api.put(`/api/crm/contacts/${selected.contact.id}`, contactPayload(selected.contact, { lead_stage: nextStage }))
      setSelected((current) => current ? { ...current, contact: { ...current.contact, lead_stage: nextStage } } : current)
      setNotice('Contact stage updated.')
    } catch (requestError) {
      setError(requestError.response?.data?.detail || 'Could not update lead stage.')
    } finally {
      setRailBusy(false)
    }
  }

  async function saveContactNote(event) {
    event.preventDefault()
    if (!selected?.contact?.id) return
    setRailBusy(true); setError(''); setNotice('')
    try {
      await api.put(`/api/crm/contacts/${selected.contact.id}`, contactPayload(selected.contact, { notes: notesDraft }))
      setSelected((current) => current ? { ...current, contact: { ...current.contact, notes: notesDraft } } : current)
      setNotice('Notes saved.')
    } catch (requestError) {
      setError(requestError.response?.data?.detail || 'Could not save notes.')
    } finally {
      setRailBusy(false)
    }
  }

  async function createQuickDeal(event) {
    event.preventDefault()
    if (!selected || !newDeal.title.trim()) return
    setRailBusy(true); setError(''); setNotice('')
    try {
      await api.post('/api/deals', {
        title: newDeal.title.trim(),
        contact_id: selected.contact?.id || null,
        company: selected.contact?.company || null,
        product_line: newDeal.product_line || 'PowerMill',
        seat_count: 1,
        value_inr: Number(newDeal.value_inr) || 0,
        stage: newDeal.stage || 'new',
        owner_name: selected.contact?.assigned_to || null,
      })
      setNewDeal({ title: '', product_line: 'PowerMill', value_inr: '', stage: 'new' })
      setShowNewDealForm(false)
      setNotice('Deal created.')
      await open(selected.id, true)
    } catch (requestError) {
      setError(requestError.response?.data?.detail || 'Could not create deal.')
    } finally {
      setRailBusy(false)
    }
  }

  async function addQuickTask(event) {
    event.preventDefault()
    if (!selected || !newTaskTitle.trim()) return
    setRailBusy(true); setError(''); setNotice('')
    try {
      await api.post('/api/tasks', {
        title: newTaskTitle.trim(),
        task_type: 'whatsapp',
        priority: 'medium',
        assigned_to: selected.contact?.assigned_to || null,
        contact_id: selected.contact?.id || null,
      })
      setNewTaskTitle('')
      setNotice('Follow-up task added.')
      await open(selected.id, true)
    } catch (requestError) {
      setError(requestError.response?.data?.detail || 'Could not add follow-up task.')
    } finally {
      setRailBusy(false)
    }
  }

  async function toggleQuickTask(task) {
    const nextStatus = task.status === 'done' ? 'open' : 'done'
    setRailBusy(true); setError('')
    try {
      await api.patch(`/api/tasks/${task.id}`, { status: nextStatus })
      setSelected((current) => current ? {
        ...current,
        tasks: (current.tasks || []).map((item) => (item.id === task.id ? { ...item, status: nextStatus } : item)),
      } : current)
    } catch (requestError) {
      setError(requestError.response?.data?.detail || 'Could not update task.')
    } finally {
      setRailBusy(false)
    }
  }

  const visibleRows = useMemo(() => {
    const sliced = rows.slice(0, pageSize)
    if (quickFilter === 'human') return sliced.filter((row) => isHuman(row))
    if (quickFilter === 'bot') return sliced.filter((row) => !isHuman(row))
    if (quickFilter === 'open24') return sliced.filter((row) => isRowWindowOpen(row, nowMs))
    return sliced
  }, [rows, quickFilter, nowMs])

  const windowInfo = useMemo(() => {
    if (!selected || selected.service_window_open === undefined || selected.service_window_open === null) {
      return null
    }
    if (selected.service_window_open === false) {
      return { open: false, label: '24h window ended' }
    }
    let remaining = null
    if (selected.service_window_expires_at) {
      remaining = Math.floor((new Date(selected.service_window_expires_at).getTime() - nowMs) / 1000)
    } else if (typeof selected.service_window_remaining_seconds === 'number') {
      const elapsed = Math.floor((nowMs - (selected._fetchedAt || nowMs)) / 1000)
      remaining = selected.service_window_remaining_seconds - elapsed
    }
    if (remaining !== null && remaining <= 0) {
      return { open: false, label: '24h window ended' }
    }
    return {
      open: true,
      label: remaining !== null ? `Open · ${formatRemainingWindow(remaining)}` : 'Open · 24h',
    }
  }, [selected, nowMs])

  const windowClosed = windowInfo ? !windowInfo.open : selected?.service_window_open === false
  const contactDigits = selected ? String(phone(selected)).replace(/\D/g, '') : ''
  const messages = selected?.messages || []
  const contact = selected?.contact || null
  const deals = Array.isArray(selected?.deals) ? selected.deals : []
  const tasks = Array.isArray(selected?.tasks) ? selected.tasks : []
  const meetings = Array.isArray(selected?.meetings) ? selected.meetings : []
  const railVisible = Boolean(selected && showContextRail)

  return <>
    <PageTitle
      kicker="WHATSAPP INBOX"
      title="Conversations"
      subtitle="Respond to inbound enquiries, hand off from automation, and update deals side by side."
      action={
        <button className="secondary-button" onClick={() => { load(); if (selected) open(selected.id) }}>
          <RefreshCw size={16} />Refresh
        </button>
      }
    />
    {error && <div className="alert error" role="alert">{error}</div>}
    {notice && <div className="alert success" role="status">{notice}</div>}

    <div
      className={`conversation-shell inbox-3col ${railVisible ? '' : 'rail-collapsed'}`.trim()}
    >
      <section className="conversation-list panel no-pad">
        <div>
          <label className="search conversation-search">
            <Search size={17} />
            <input
              value={q}
              onChange={(event) => { setQ(event.target.value); setPage(0) }}
              placeholder="Search name, phone, or message…"
              aria-label="Search conversations"
            />
          </label>
          <div className="quick-pills" role="group" aria-label="Filter conversations" style={{ padding: '0 14px 12px' }}>
            {[
              ['all', 'All'],
              ['human', 'Human'],
              ['bot', 'Bot'],
              ['open24', '24h Open'],
            ].map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={`filter-chip ${quickFilter === key ? 'active' : ''}`}
                onClick={() => setQuickFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
        <div className="conversation-rows">
          {loading ? (
            <div className="empty"><Loader2 className="spin" size={20} /> Loading conversations…</div>
          ) : visibleRows.length ? visibleRows.map((row) => (
            <button
              key={row.id}
              className={`conversation-row ${selected?.id === row.id ? 'active' : ''}`}
              onClick={() => open(row.id)}
            >
              <span className="conversation-avatar">{person(row).slice(0, 1).toUpperCase()}</span>
              <span className="conversation-copy">
                <strong>{person(row)}</strong>
                <small>{preview(row)}</small>
                <em>{when(first(row.last_message_at, row.updated_at, row.created_at))}</em>
              </span>
              <span className={`control-dot ${isHuman(row) ? 'human' : 'bot'}`} title={isHuman(row) ? 'Human controlled' : 'Bot controlled'} />
            </button>
          )) : <div className="empty">No conversations match this filter.</div>}
        </div>
        {(page > 0 || rows.length > pageSize) && (
          <nav className="conversation-list-pager" aria-label="Conversation pages">
            <button className="secondary-button compact" disabled={loading || page === 0} onClick={() => setPage(page - 1)}>Previous</button>
            <button className="secondary-button compact" disabled={loading || rows.length <= pageSize} onClick={() => setPage(page + 1)}>Next</button>
          </nav>
        )}
      </section>

      <section className="conversation-detail panel no-pad">
        {selected ? <>
          <header className="conversation-head">
            <div className="conversation-identity">
              <div className="conversation-title-row">
                <strong>{person(selected)}</strong>
                {windowInfo && (
                  <span className={`badge ${windowInfo.open ? 'badge-success' : 'badge-warning'} window-badge ${windowInfo.open ? 'open' : 'closed'}`}>
                    {windowInfo.open ? <Clock3 size={12} /> : <AlertTriangle size={12} />}
                    {windowInfo.label}
                  </span>
                )}
              </div>
              <span>{phone(selected)}</span>
            </div>
            <div className="conversation-actions">
              {publishedFlows.length > 0 && (
                <div className="inbox-flow-trigger">
                  <select
                    aria-label="Run DM Flow"
                    value={selectedFlowId}
                    onChange={(event) => setSelectedFlowId(event.target.value)}
                    disabled={flowBusy}
                  >
                    <option value="">Run DM Flow…</option>
                    {publishedFlows.map((flow) => (
                      <option key={flow.id} value={flow.id}>{flow.name}</option>
                    ))}
                  </select>
                  <Hint label="Launch selected published DM flow on this conversation">
                    <button
                      type="button"
                      className="secondary-button compact"
                      disabled={!selectedFlowId || flowBusy}
                      onClick={triggerDmFlow}
                      aria-label="Trigger selected DM flow"
                    >
                      {flowBusy ? <Loader2 size={14} className="spin" /> : <Play size={14} />}
                      Run
                    </button>
                  </Hint>
                </div>
              )}
              <span className="control-label">
                {isHuman(selected) ? <><Headphones size={15} />Human</> : <><Bot size={15} />Bot</>}
              </span>
              {isHuman(selected)
                ? <Hint label="Let the bot handle future replies"><button disabled={busy} className="secondary-button compact" onClick={() => changeControl('return-to-bot')}>Return to bot</button></Hint>
                : <Hint label="Pause the bot and reply manually"><button disabled={busy} className="primary-button compact" onClick={() => changeControl('take-over')}>Take over</button></Hint>}
              <button
                type="button"
                className="icon-button compact"
                aria-label={showContextRail ? 'Hide contact panel' : 'Show contact panel'}
                title={showContextRail ? 'Hide contact details' : 'Show contact details'}
                onClick={() => setShowContextRail((current) => !current)}
              >
                <PanelRight size={16} />
              </button>
              <button className="icon-button mobile-detail-close" aria-label="Close conversation" onClick={() => { openRequest.current += 1; setSelected(null) }}><X /></button>
            </div>
          </header>

          <div className="message-stream">
            {hasMore && <button className="secondary-button compact" disabled={busy} onClick={loadOlder}>Load earlier messages</button>}
            {messages.length ? messages.map((message, index) => {
              const meta = parseMeta(message.metadata_json)
              const isMobileApp = message.sender === 'mobile_app' || meta.mobile_echo === true
              const isAutoReply = Boolean(meta.suspected_auto_reply)
              const isHistory = Boolean(meta.history_backfill)
              return (
                <article key={message.id || index} className={`message-bubble ${incoming(message) ? 'inbound' : 'outbound'}`}>
                  {(isMobileApp || isAutoReply || isHistory) && (
                    <div className="message-badges">
                      {isMobileApp && (
                        <span className="badge badge-success msg-badge badge-mobile">
                          <Smartphone size={11} /> Sent from phone
                        </span>
                      )}
                      {isAutoReply && (
                        <span className="badge badge-warning msg-badge badge-autoreply" title={meta.auto_reply_reason || 'Detected automated reply'}>
                          <ShieldAlert size={11} /> Auto-reply ignored
                        </span>
                      )}
                      {isHistory && (
                        <span className="badge badge-neutral msg-badge badge-history">
                          <History size={11} /> History
                        </span>
                      )}
                    </div>
                  )}
                  <p>{messageText(message)}</p>
                  {message.bot_reply_status === 'review' && <small>Check WhatsApp before replying. The automated reply could not be confirmed.</small>}
                  <small>{when(first(message.occurred_at, message.sent_at, message.created_at, message.timestamp))}{!incoming(message) && message.status ? ` · ${message.status}` : ''}</small>
                </article>
              )
            }) : <div className="empty"><UserRound size={24} /> No messages in this conversation yet.</div>}
          </div>

          <form className={`message-composer ${windowClosed && !templateId ? 'coex-closed-composer' : ''}`} onSubmit={send}>
            <div className="reply-fields">
              <p className="muted composer-help">
                {windowClosed
                  ? '24h reply window ended — send free-text in WhatsApp Business App or re-open with a template'
                  : 'Take over to reply. Templates work outside the reply window.'}
              </p>
              <label>
                Message type
                <SelectField
                  aria-label="Message type"
                  value={templateId}
                  onChange={(id) => selectTemplateById(id)}
                  options={[{ value: '', label: 'Free text' }, ...templates.map((template) => ({ value: String(template.id), label: template.name }))]}
                />
              </label>
              {templateId ? (
                <>
                  <p className="composer-template-preview">{templates.find((item) => String(item.id) === templateId)?.body}</p>
                  {parameters.map((value, index) => (
                    <label key={index}>
                      Value for {`{{${index + 1}}}`}
                      <input
                        required
                        value={value}
                        onChange={(event) => setParameters((current) => current.map((item, position) => position === index ? event.target.value : item))}
                      />
                    </label>
                  ))}
                </>
              ) : (
                <textarea
                  aria-label="Reply message"
                  rows="2"
                  value={reply}
                  onChange={(event) => setReply(event.target.value)}
                  placeholder={
                    isHuman(selected)
                      ? (windowClosed ? 'Draft a message to open in WhatsApp Business App…' : 'Type a WhatsApp reply…')
                      : 'Take over to send a manual reply…'
                  }
                  disabled={!isHuman(selected) || busy}
                />
              )}
              {windowClosed && !templateId && (
                <div className="coex-composer-actions">
                  <button
                    type="button"
                    className="primary-button compact"
                    disabled={!contactDigits}
                    onClick={openInWhatsAppApp}
                  >
                    <Smartphone size={15} />
                    Open in WhatsApp Business App
                    <ExternalLink size={13} />
                  </button>
                  <button
                    type="button"
                    className="secondary-button compact"
                    disabled={busy}
                    onClick={reopenWithTemplateShortcut}
                  >
                    <FileText size={15} />
                    Re-open with template
                  </button>
                </div>
              )}
            </div>
            {(!windowClosed || templateId) && (
              <button
                className="primary-button"
                disabled={!isHuman(selected) || busy || (!templateId && !reply.trim()) || (templateId && parameters.some((value) => !value.trim()))}
              >
                <Send size={16} />Send
              </button>
            )}
          </form>
        </> : <div className="conversation-placeholder"><Bot size={34} /><h2>Select a conversation</h2><p>Messages and contact context will appear here.</p></div>}
      </section>

      {railVisible && (
        <aside className="context-rail open panel no-pad" aria-label="Contact and deal context">
          <div className="context-section">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
              <h3>Contact 360</h3>
              <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <button
                  type="button"
                  className="secondary-button compact"
                  style={{ height: 28, minHeight: 28, padding: '0 9px', fontSize: 11 }}
                  onClick={() => navigate('/crm')}
                >
                  View CRM
                </button>
                <button
                  type="button"
                  className="icon-button compact"
                  aria-label="Close contact panel"
                  title="Close contact panel"
                  onClick={() => setShowContextRail(false)}
                >
                  <X size={15} />
                </button>
              </div>
            </div>
            <div style={{ display: 'grid', gap: 6, fontSize: 12 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, color: 'var(--ink)' }}>
                <Building2 size={13} style={{ color: 'var(--muted)', flexShrink: 0 }} />
                <span>{contact?.company || 'No company'}</span>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, color: 'var(--muted)' }}>
                <MapPin size={13} style={{ flexShrink: 0 }} />
                <span>{contact?.city || 'No city'}</span>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, color: 'var(--muted)' }}>
                <UserRound size={13} style={{ flexShrink: 0 }} />
                <span>Owner: {contact?.assigned_to || 'Unassigned'}</span>
              </div>
            </div>
            {contact?.id && (
              <label style={{ marginTop: 4 }}>
                Lead stage
                <select
                  aria-label="Contact lead stage"
                  value={contact.lead_stage || 'new'}
                  disabled={railBusy}
                  style={{ minHeight: 34, fontSize: 12 }}
                  onChange={(event) => updateContactStage(event.target.value)}
                >
                  {LEAD_STAGES.map((stage) => (
                    <option key={stage.key} value={stage.key}>{stage.label}</option>
                  ))}
                </select>
              </label>
            )}
          </div>

          {contact?.id && (
            <form className="context-section" onSubmit={saveContactNote}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <h3>Notes</h3>
                <button
                  type="submit"
                  className="secondary-button compact"
                  style={{ minHeight: 26, padding: '0 8px', fontSize: 11 }}
                  disabled={railBusy || notesDraft === (contact.notes || '')}
                >
                  <Save size={12} />Save
                </button>
              </div>
              <textarea
                rows="3"
                aria-label="Contact notes"
                value={notesDraft}
                onChange={(event) => setNotesDraft(event.target.value)}
                placeholder="Add sales notes…"
                style={{ fontSize: 12 }}
              />
            </form>
          )}

          <div className="context-section">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
              <h3 style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
                <Briefcase size={12} />Active Deals ({deals.length})
              </h3>
              <button
                type="button"
                className="secondary-button compact"
                style={{ minHeight: 26, padding: '0 8px', fontSize: 11 }}
                onClick={() => setShowNewDealForm((current) => !current)}
              >
                <Plus size={12} />{showNewDealForm ? 'Close' : 'New Deal'}
              </button>
            </div>

            {showNewDealForm && (
              <form onSubmit={createQuickDeal} style={{ display: 'grid', gap: 7, padding: 10, border: '1px solid var(--line)', borderRadius: 8 }}>
                <input
                  required
                  value={newDeal.title}
                  onChange={(event) => setNewDeal((current) => ({ ...current, title: event.target.value }))}
                  placeholder="Deal title"
                  style={{ minHeight: 32, fontSize: 12 }}
                />
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 6 }}>
                  <select
                    value={newDeal.product_line}
                    onChange={(event) => setNewDeal((current) => ({ ...current, product_line: event.target.value }))}
                    style={{ minHeight: 32, fontSize: 12 }}
                  >
                    {PRODUCT_LINES.map((line) => <option key={line} value={line}>{line}</option>)}
                  </select>
                  <input
                    type="number"
                    min="0"
                    step="1000"
                    value={newDeal.value_inr}
                    onChange={(event) => setNewDeal((current) => ({ ...current, value_inr: event.target.value }))}
                    placeholder="Value ₹"
                    style={{ minHeight: 32, fontSize: 12 }}
                  />
                </div>
                <button type="submit" className="primary-button compact" style={{ minHeight: 30, fontSize: 12 }} disabled={railBusy || !newDeal.title.trim()}>
                  Create deal
                </button>
              </form>
            )}

            {deals.length ? (
              <div style={{ display: 'grid', gap: 7 }}>
                {deals.map((deal) => (
                  <button
                    key={deal.id}
                    type="button"
                    onClick={() => navigate('/pipeline')}
                    style={{
                      display: 'grid',
                      gap: 3,
                      padding: '8px 10px',
                      border: '1px solid var(--line)',
                      borderRadius: 8,
                      background: 'transparent',
                      textAlign: 'left',
                      cursor: 'pointer',
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6, alignItems: 'baseline' }}>
                      <strong style={{ fontSize: 12 }}>{deal.title}</strong>
                      <strong style={{ fontSize: 12, fontVariantNumeric: 'tabular-nums' }}>{formatINR(deal.value_inr)}</strong>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                      <span className="badge badge-neutral">{deal.product_line || 'CAM'}</span>
                      <span className="badge badge-accent">{deal.stage}</span>
                    </div>
                  </button>
                ))}
              </div>
            ) : (
              <p className="muted" style={{ margin: 0, fontSize: 12 }}>No active deals yet.</p>
            )}
          </div>

          <div className="context-section">
            <h3 style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
              <Calendar size={12} />Upcoming Meetings ({meetings.length})
            </h3>
            {meetings.length ? (
              <div style={{ display: 'grid', gap: 6 }}>
                {meetings.map((meeting) => (
                  <div key={meeting.id} style={{ padding: '7px 9px', border: '1px solid var(--line)', borderRadius: 8, fontSize: 12 }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                      <strong>{meeting.interest || 'Technical discussion'}</strong>
                      <span className="badge badge-neutral">{meeting.status}</span>
                    </div>
                    <small className="muted">{when(meeting.start_at)}</small>
                  </div>
                ))}
              </div>
            ) : (
              <p className="muted" style={{ margin: 0, fontSize: 12 }}>No upcoming meetings.</p>
            )}
          </div>

          <div className="context-section">
            <h3 style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
              <CheckSquare size={12} />Follow-Up Tasks ({tasks.filter((task) => task.status !== 'done').length})
            </h3>
            {tasks.length ? (
              <div style={{ display: 'grid', gap: 6 }}>
                {tasks.map((task) => (
                  <label
                    key={task.id}
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 7,
                      margin: 0,
                      padding: '6px 8px',
                      border: '1px solid var(--line)',
                      borderRadius: 8,
                      cursor: 'pointer',
                      fontSize: 12,
                    }}
                  >
                    <input
                      type="checkbox"
                      checked={task.status === 'done'}
                      disabled={railBusy}
                      style={{ width: 15, height: 15, minHeight: 15, marginTop: 2 }}
                      onChange={() => toggleQuickTask(task)}
                    />
                    <span style={{ display: 'grid', gap: 1 }}>
                      <strong style={task.status === 'done' ? { textDecoration: 'line-through', color: 'var(--muted)' } : undefined}>
                        {task.title}
                      </strong>
                      {task.due_at && <small className="muted">{when(task.due_at)}</small>}
                    </span>
                  </label>
                ))}
              </div>
            ) : (
              <p className="muted" style={{ margin: 0, fontSize: 12 }}>No open follow-ups.</p>
            )}
            <form onSubmit={addQuickTask} style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: 6, marginTop: 4 }}>
              <input
                value={newTaskTitle}
                onChange={(event) => setNewTaskTitle(event.target.value)}
                placeholder="+ Add follow-up task…"
                aria-label="Add follow-up task"
                style={{ minHeight: 32, fontSize: 12 }}
              />
              <button
                type="submit"
                className="secondary-button compact"
                style={{ minHeight: 32, padding: '0 10px', fontSize: 12 }}
                disabled={railBusy || !newTaskTitle.trim()}
              >
                Add
              </button>
            </form>
          </div>
        </aside>
      )}
    </div>
  </>
}
