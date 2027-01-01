import {
  AlertTriangle,
  Briefcase,
  Building2,
  Calendar,
  CheckSquare,
  Clock3,
  Columns3,
  List,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  UserRound,
  X,
} from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import api from '../api'
import ConfirmDialog from '../components/ConfirmDialog'
import useDebouncedValue from '../hooks/useDebouncedValue'
import { PageTitle } from './Dashboard'

const PRODUCT_LINES = [
  'PowerMill',
  'Fusion CAM',
  'FeatureCAM',
  'PowerShape',
  'Post-Processor',
  'AMC / Renewal',
  'Training',
]

const LOST_REASONS = [
  'Price / Budget',
  'Competitor (Mastercam/SolidCAM/NX)',
  'No Requirement Now',
  'No Response',
  'Other',
]

const TASK_TYPES = [
  { value: 'call', label: 'Call' },
  { value: 'whatsapp', label: 'WhatsApp' },
  { value: 'demo', label: 'Demo' },
  { value: 'quote', label: 'Send Quote' },
  { value: 'site_visit', label: 'Site Visit' },
  { value: 'renewal', label: 'Renewal' },
]

const TASK_PRIORITIES = [
  { value: 'high', label: 'High', badge: 'badge-danger' },
  { value: 'medium', label: 'Medium', badge: 'badge-warning' },
  { value: 'low', label: 'Low', badge: 'badge-neutral' },
]

function resolveStages(byStage) {
  const keys = byStage && typeof byStage === 'object' ? Object.keys(byStage) : []
  const newKey = keys.includes('new_lead') ? 'new_lead' : 'new'
  const demoKey = keys.includes('demo') && !keys.includes('demo_scheduled') ? 'demo' : 'demo_scheduled'
  const proposalKey = keys.includes('proposal_sent') ? 'proposal_sent' : 'proposal'
  return [
    { key: newKey, aliases: ['new', 'new_lead'], label: 'New Lead', defaultProb: 15, badgeClass: 'badge-neutral' },
    { key: 'qualified', aliases: ['qualified'], label: 'Qualified', defaultProb: 35, badgeClass: 'badge-accent' },
    { key: demoKey, aliases: ['demo_scheduled', 'demo'], label: 'Demo Scheduled', defaultProb: 55, badgeClass: 'badge-accent' },
    { key: proposalKey, aliases: ['proposal', 'proposal_sent'], label: 'Proposal Sent', defaultProb: 75, badgeClass: 'badge-warning' },
    { key: 'won', aliases: ['won'], label: 'Won', defaultProb: 100, badgeClass: 'badge-success' },
    { key: 'lost', aliases: ['lost'], label: 'Lost', defaultProb: 0, badgeClass: 'badge-danger' },
  ]
}

function formatINR(value) {
  const amount = Number(value || 0)
  if (!Number.isFinite(amount)) return '₹0'
  return `₹${Math.round(amount).toLocaleString('en-IN')}`
}

function formatDate(value) {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleDateString('en-IN', { dateStyle: 'medium', timeZone: 'Asia/Kolkata' })
}

function formatDateTime(value) {
  if (!value) return 'No due date'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Kolkata' })
}

function errorMessage(error, fallback) {
  const detail = error?.response?.data?.detail
  if (Array.isArray(detail)) return detail.map((item) => item?.msg || String(item)).join('; ')
  return detail || fallback
}

function isTaskOverdue(task) {
  if (!task || task.status === 'done' || !task.due_at) return false
  const due = new Date(task.due_at).getTime()
  return Number.isFinite(due) && due < Date.now()
}

function staleDaysFor(deal) {
  const candidate = deal?.days_in_stage ?? deal?.stale_days ?? deal?.days_since_update
  if (typeof candidate === 'number' && Number.isFinite(candidate)) return Math.max(1, Math.round(candidate))
  const updated = deal?.stage_updated_at || deal?.updated_at || deal?.created_at
  if (!updated) return 7
  const diff = Math.floor((Date.now() - new Date(updated).getTime()) / 86400000)
  return Math.max(1, Number.isFinite(diff) ? diff : 7)
}

function blankDeal(defaultStage = 'new', defaultProb = 15) {
  return {
    title: '',
    company: '',
    contact_id: '',
    product_line: 'PowerMill',
    seat_count: 1,
    value_inr: '',
    stage: defaultStage,
    probability: defaultProb,
    owner_name: '',
    expected_close_date: '',
    lost_reason: '',
    notes: '',
  }
}

const blankTask = {
  title: '',
  task_type: 'call',
  due_at: '',
  priority: 'medium',
  assigned_to: '',
  deal_id: '',
  contact_id: '',
}

export default function Pipeline() {
  const [searchParams, setSearchParams] = useSearchParams()
  const initialTab = searchParams.get('tab') === 'tasks'
    ? 'tasks'
    : searchParams.get('tab') === 'list'
      ? 'list'
      : 'board'

  const [activeTab, setActiveTab] = useState(initialTab)
  const [deals, setDeals] = useState([])
  const [summary, setSummary] = useState(null)
  const [tasks, setTasks] = useState([])
  const [contacts, setContacts] = useState([])

  const [q, setQ] = useState('')
  const debouncedQ = useDebouncedValue(q)
  const [productFilter, setProductFilter] = useState('All')
  const [ownerFilter, setOwnerFilter] = useState('')
  const [staleOnly, setStaleOnly] = useState(false)
  const [taskFilter, setTaskFilter] = useState('open')

  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  const [dragDealId, setDragDealId] = useState(null)
  const [dragOverStage, setDragOverStage] = useState(null)

  const [drawerOpen, setDrawerOpen] = useState(false)
  const [editingDeal, setEditingDeal] = useState(null)
  const [dealDraft, setDealDraft] = useState(() => blankDeal())
  const [drawerTasks, setDrawerTasks] = useState([])
  const [drawerTaskTitle, setDrawerTaskTitle] = useState('')
  const [drawerTaskType, setDrawerTaskType] = useState('call')
  const [drawerTaskDue, setDrawerTaskDue] = useState('')
  const [drawerTaskPriority, setDrawerTaskPriority] = useState('medium')

  const [lostModal, setLostModal] = useState(null)
  const [lostReason, setLostReason] = useState(LOST_REASONS[0])
  const [lostNote, setLostNote] = useState('')

  const [deleteDealTarget, setDeleteDealTarget] = useState(null)
  const [deleteTaskTarget, setDeleteTaskTarget] = useState(null)

  const [newTask, setNewTask] = useState(blankTask)

  const stages = useMemo(() => resolveStages(summary?.by_stage), [summary?.by_stage])
  const stageByValue = useMemo(() => {
    const map = new Map()
    for (const stage of stages) {
      map.set(stage.key, stage)
      for (const alias of stage.aliases) map.set(alias, stage)
    }
    return map
  }, [stages])

  async function loadDeals(silent = false) {
    if (!silent) { setLoading(true); setError('') }
    try {
      const params = {}
      if (debouncedQ.trim()) params.q = debouncedQ.trim()
      if (productFilter && productFilter !== 'All') params.product_line = productFilter
      if (ownerFilter) params.owner = ownerFilter
      const { data } = await api.get('/api/deals', { params })
      const items = Array.isArray(data) ? data : (data?.items || [])
      setDeals(items)
      setSummary(Array.isArray(data) ? null : (data?.summary || null))
    } catch (err) {
      setError(errorMessage(err, 'Could not load deals.'))
    } finally {
      if (!silent) setLoading(false)
    }
  }

  async function loadTasks() {
    try {
      const { data } = await api.get('/api/tasks')
      setTasks(Array.isArray(data) ? data : (data?.items || []))
    } catch {
      // Keep deals usable even if tasks fail to load.
    }
  }

  async function loadContacts() {
    try {
      const { data } = await api.get('/api/crm/contacts', { params: { page: 1, page_size: 100 } })
      const items = Array.isArray(data) ? data : (data?.items || [])
      setContacts(items)
    } catch {
      // Contact list is optional for deal entry.
    }
  }

  async function loadAll() {
    setError('')
    await Promise.all([loadDeals(), loadTasks()])
  }

  useEffect(() => {
    loadDeals()
  }, [debouncedQ, productFilter, ownerFilter])

  useEffect(() => {
    loadTasks()
    loadContacts()
  }, [])

  useEffect(() => {
    if (searchParams.get('new') === '1') {
      const stage = stages[0]
      setEditingDeal(null)
      setDealDraft(blankDeal(stage.key, stage.defaultProb))
      setDrawerTasks([])
      setDrawerOpen(true)
      const next = new URLSearchParams(searchParams)
      next.delete('new')
      setSearchParams(next, { replace: true })
    }
  }, [searchParams, stages, setSearchParams])

  const owners = useMemo(() => {
    const unique = new Set()
    for (const deal of deals) {
      if (deal.owner_name) unique.add(deal.owner_name)
    }
    if (ownerFilter) unique.add(ownerFilter)
    return [...unique].sort((a, b) => a.localeCompare(b))
  }, [deals, ownerFilter])

  const visibleDeals = useMemo(() => {
    const needle = debouncedQ.trim().toLowerCase()
    return deals.filter((deal) => {
      if (staleOnly && !deal.is_stale) return false
      if (productFilter !== 'All' && deal.product_line !== productFilter) return false
      if (ownerFilter && deal.owner_name !== ownerFilter) return false
      if (needle) {
        const hay = `${deal.title || ''} ${deal.company || ''} ${deal.contact_name || ''} ${deal.product_line || ''} ${deal.owner_name || ''}`.toLowerCase()
        if (!hay.includes(needle)) return false
      }
      return true
    })
  }, [deals, staleOnly, productFilter, ownerFilter, debouncedQ])

  const staleCount = useMemo(() => deals.filter((deal) => deal.is_stale).length, [deals])

  const computedStats = useMemo(() => {
    let openValue = 0
    let weighted = 0
    let wonValue = 0
    let openCount = 0
    for (const deal of deals) {
      const val = Number(deal.value_inr || 0)
      if (deal.stage === 'won') {
        wonValue += val
      } else if (deal.stage !== 'lost') {
        openValue += val
        openCount += 1
        const prob = deal.probability ?? stageByValue.get(deal.stage)?.defaultProb ?? 25
        weighted += (val * Number(prob)) / 100
      }
    }
    return {
      total_value_inr: summary?.total_value_inr ?? openValue,
      weighted_value_inr: summary?.weighted_value_inr ?? weighted,
      won_value_inr: summary?.won_value_inr ?? wonValue,
      open_count: summary?.open_count ?? openCount,
    }
  }, [deals, summary, stageByValue])

  const openTasksCount = useMemo(() => tasks.filter((task) => task.status !== 'done').length, [tasks])
  const overdueTasksCount = useMemo(() => tasks.filter((task) => isTaskOverdue(task)).length, [tasks])
  const completedTasksCount = useMemo(() => tasks.filter((task) => task.status === 'done').length, [tasks])

  const filteredTasks = useMemo(() => {
    return tasks.filter((task) => {
      if (taskFilter === 'overdue') return isTaskOverdue(task)
      if (taskFilter === 'open') return task.status !== 'done'
      if (taskFilter === 'done') return task.status === 'done'
      return true
    }).sort((a, b) => {
      if (a.status !== b.status) return a.status === 'done' ? 1 : -1
      const aTime = a.due_at ? new Date(a.due_at).getTime() : Number.MAX_SAFE_INTEGER
      const bTime = b.due_at ? new Date(b.due_at).getTime() : Number.MAX_SAFE_INTEGER
      return aTime - bTime
    })
  }, [tasks, taskFilter])

  const hasActiveFilters = Boolean(q.trim() || productFilter !== 'All' || ownerFilter || staleOnly)

  function clearFilters() {
    setQ('')
    setProductFilter('All')
    setOwnerFilter('')
    setStaleOnly(false)
  }

  function openNewDeal(stageKey) {
    const stage = stageByValue.get(stageKey) || stages[0]
    setEditingDeal(null)
    setDealDraft(blankDeal(stage.key, stage.defaultProb))
    setDrawerTasks([])
    setDrawerTaskTitle('')
    setError('')
    setNotice('')
    setDrawerOpen(true)
  }

  async function openEditDeal(deal) {
    const resolved = stageByValue.get(deal.stage) || stages[0]
    setEditingDeal(deal)
    setDealDraft({
      title: deal.title || '',
      company: deal.company || '',
      contact_id: deal.contact_id ? String(deal.contact_id) : '',
      product_line: deal.product_line || 'PowerMill',
      seat_count: deal.seat_count ?? 1,
      value_inr: deal.value_inr ?? '',
      stage: resolved.key,
      probability: deal.probability ?? resolved.defaultProb,
      owner_name: deal.owner_name || '',
      expected_close_date: deal.expected_close_date ? String(deal.expected_close_date).slice(0, 10) : '',
      lost_reason: deal.lost_reason || '',
      notes: deal.notes || '',
    })
    setDrawerTaskTitle('')
    setDrawerTaskDue('')
    setDrawerTaskType('call')
    setDrawerTaskPriority('medium')
    setError('')
    setNotice('')
    setDrawerOpen(true)
    try {
      const { data } = await api.get('/api/tasks', { params: { deal_id: deal.id } })
      setDrawerTasks(Array.isArray(data) ? data : (data?.items || []))
    } catch {
      setDrawerTasks(tasks.filter((task) => Number(task.deal_id) === Number(deal.id)))
    }
  }

  function closeDrawer() {
    setDrawerOpen(false)
    setEditingDeal(null)
  }

  async function saveDeal(event) {
    event.preventDefault()
    if (!dealDraft.title.trim()) {
      setError('Please enter a deal title.')
      return
    }
    if (dealDraft.stage === 'lost' && editingDeal && editingDeal.stage !== 'lost' && !dealDraft.lost_reason.trim()) {
      setLostModal({ deal: editingDeal, targetStage: 'lost', fromDrawer: true })
      setLostReason(LOST_REASONS[0])
      setLostNote('')
      return
    }
    setBusy(true); setError(''); setNotice('')
    const payload = {
      title: dealDraft.title.trim(),
      company: dealDraft.company.trim() || null,
      contact_id: dealDraft.contact_id ? Number(dealDraft.contact_id) : null,
      product_line: dealDraft.product_line || 'PowerMill',
      seat_count: Math.max(1, Number(dealDraft.seat_count) || 1),
      value_inr: Number(dealDraft.value_inr) || 0,
      stage: dealDraft.stage,
      probability: dealDraft.probability === '' ? undefined : Math.min(100, Math.max(0, Number(dealDraft.probability))),
      owner_name: dealDraft.owner_name.trim() || null,
      expected_close_date: dealDraft.expected_close_date
        ? new Date(`${String(dealDraft.expected_close_date).slice(0, 10)}T12:00:00+05:30`).toISOString()
        : null,
      notes: dealDraft.notes.trim() || null,
    }
    if (dealDraft.stage === 'lost' && dealDraft.lost_reason.trim()) {
      payload.lost_reason = dealDraft.lost_reason.trim()
    }
    try {
      if (editingDeal) {
        await api.patch(`/api/deals/${editingDeal.id}`, payload)
        setNotice('Deal updated.')
      } else {
        await api.post('/api/deals', payload)
        setNotice('Deal created.')
      }
      closeDrawer()
      await loadDeals(true)
    } catch (err) {
      setError(errorMessage(err, 'Deal could not be saved.'))
    } finally {
      setBusy(false)
    }
  }

  async function moveDealStage(deal, targetStageKey) {
    if (!deal || !targetStageKey) return
    const currentResolved = stageByValue.get(deal.stage)?.key || deal.stage
    if (currentResolved === targetStageKey) return
    if (targetStageKey === 'lost') {
      setLostModal({ deal, targetStage: targetStageKey, fromDrawer: false })
      setLostReason(LOST_REASONS[0])
      setLostNote('')
      return
    }
    const targetStage = stageByValue.get(targetStageKey)
    setBusy(true); setError(''); setNotice('')
    try {
      await api.patch(`/api/deals/${deal.id}`, {
        stage: targetStageKey,
        probability: targetStage?.defaultProb,
      })
      setNotice(`Moved "${deal.title}" to ${targetStage?.label || targetStageKey}.`)
      await loadDeals(true)
    } catch (err) {
      setError(errorMessage(err, 'Could not move deal.'))
    } finally {
      setBusy(false)
    }
  }

  async function confirmMarkLost(event) {
    event.preventDefault()
    if (!lostModal?.deal) return
    const reasonText = lostNote.trim() ? `${lostReason}: ${lostNote.trim()}` : lostReason
    setBusy(true); setError(''); setNotice('')
    try {
      await api.patch(`/api/deals/${lostModal.deal.id}`, {
        stage: lostModal.targetStage || 'lost',
        probability: 0,
        lost_reason: reasonText,
      })
      setNotice(`Marked "${lostModal.deal.title}" as Lost.`)
      const wasFromDrawer = lostModal.fromDrawer
      setLostModal(null)
      if (wasFromDrawer) closeDrawer()
      await loadDeals(true)
    } catch (err) {
      setError(errorMessage(err, 'Could not update deal stage.'))
    } finally {
      setBusy(false)
    }
  }

  async function confirmDeleteDeal() {
    if (!deleteDealTarget) return
    setBusy(true); setError(''); setNotice('')
    try {
      await api.delete(`/api/deals/${deleteDealTarget.id}`)
      setNotice(`Deleted deal "${deleteDealTarget.title}".`)
      if (editingDeal?.id === deleteDealTarget.id) closeDrawer()
      setDeleteDealTarget(null)
      await Promise.all([loadDeals(true), loadTasks()])
    } catch (err) {
      setError(errorMessage(err, 'Could not delete deal.'))
      throw new Error(errorMessage(err, 'Could not delete deal.'))
    } finally {
      setBusy(false)
    }
  }

  async function createDrawerTask(event) {
    event.preventDefault()
    if (!editingDeal || !drawerTaskTitle.trim()) return
    setBusy(true); setError('')
    try {
      await api.post('/api/tasks', {
        title: drawerTaskTitle.trim(),
        task_type: drawerTaskType,
        due_at: drawerTaskDue ? new Date(drawerTaskDue).toISOString() : null,
        priority: drawerTaskPriority,
        assigned_to: editingDeal.owner_name || null,
        deal_id: editingDeal.id,
        contact_id: editingDeal.contact_id || null,
      })
      setDrawerTaskTitle('')
      setDrawerTaskDue('')
      const { data } = await api.get('/api/tasks', { params: { deal_id: editingDeal.id } })
      setDrawerTasks(Array.isArray(data) ? data : (data?.items || []))
      await loadTasks()
    } catch (err) {
      setError(errorMessage(err, 'Could not create follow-up task.'))
    } finally {
      setBusy(false)
    }
  }

  async function createStandaloneTask(event) {
    event.preventDefault()
    if (!newTask.title.trim()) return
    setBusy(true); setError(''); setNotice('')
    try {
      await api.post('/api/tasks', {
        title: newTask.title.trim(),
        task_type: newTask.task_type,
        due_at: newTask.due_at ? new Date(newTask.due_at).toISOString() : null,
        priority: newTask.priority,
        assigned_to: newTask.assigned_to.trim() || null,
        deal_id: newTask.deal_id ? Number(newTask.deal_id) : null,
        contact_id: newTask.contact_id ? Number(newTask.contact_id) : null,
      })
      setNewTask(blankTask)
      setNotice('Follow-up task added.')
      await loadTasks()
    } catch (err) {
      setError(errorMessage(err, 'Could not create task.'))
    } finally {
      setBusy(false)
    }
  }

  async function toggleTaskStatus(task) {
    const nextStatus = task.status === 'done' ? 'open' : 'done'
    setBusy(true); setError('')
    try {
      await api.patch(`/api/tasks/${task.id}`, { status: nextStatus })
      await loadTasks()
      if (editingDeal) {
        setDrawerTasks((current) => current.map((item) => (item.id === task.id ? { ...item, status: nextStatus } : item)))
      }
    } catch (err) {
      setError(errorMessage(err, 'Could not update task.'))
    } finally {
      setBusy(false)
    }
  }

  async function confirmDeleteTask() {
    if (!deleteTaskTarget) return
    setBusy(true); setError('')
    try {
      await api.delete(`/api/tasks/${deleteTaskTarget.id}`)
      setDeleteTaskTarget(null)
      if (editingDeal) {
        setDrawerTasks((current) => current.filter((item) => item.id !== deleteTaskTarget.id))
      }
      await loadTasks()
    } catch (err) {
      setError(errorMessage(err, 'Could not delete task.'))
      throw new Error(errorMessage(err, 'Could not delete task.'))
    } finally {
      setBusy(false)
    }
  }

  function handleContactSelect(contactId) {
    const found = contacts.find((item) => String(item.id) === String(contactId))
    setDealDraft((current) => ({
      ...current,
      contact_id: contactId,
      company: current.company || found?.company || '',
      owner_name: current.owner_name || found?.assigned_to || '',
    }))
  }

  function handleStageDraftChange(stageKey) {
    const stage = stageByValue.get(stageKey)
    setDealDraft((current) => ({
      ...current,
      stage: stageKey,
      probability: stage ? stage.defaultProb : current.probability,
    }))
  }

  function handleDrop(event, targetStageKey) {
    event.preventDefault()
    const droppedId = Number(event.dataTransfer.getData('text/plain') || dragDealId)
    setDragDealId(null)
    setDragOverStage(null)
    if (!droppedId) return
    const deal = deals.find((item) => Number(item.id) === droppedId)
    if (deal) moveDealStage(deal, targetStageKey)
  }

  return <>
    <PageTitle
      kicker="SALES PIPELINE"
      title="Deal pipeline"
      subtitle="Track CAD/CAM opportunities by stage, forecast revenue, and manage sales follow-ups."
      action={
        <div className="page-actions">
          <button type="button" className="secondary-button" onClick={loadAll} disabled={loading || busy}>
            <RefreshCw size={15} className={loading ? 'spin' : ''} />
            Refresh
          </button>
          <button type="button" className="primary-button" onClick={() => openNewDeal(stages[0].key)}>
            <Plus size={16} />
            New Deal
          </button>
        </div>
      }
    />

    {error && !drawerOpen && !lostModal && <div className="alert error" role="alert">{error}</div>}
    {notice && !drawerOpen && <div className="alert success" role="status">{notice}</div>}

    <section className="stat-strip" aria-label="Pipeline summary">
      <div className="stat-strip-item">
        <span className="stat-strip-label">Open Pipeline</span>
        <strong style={{ fontVariantNumeric: 'tabular-nums' }}>{formatINR(computedStats.total_value_inr)}</strong>
      </div>
      <div className="stat-strip-item">
        <span className="stat-strip-label">Weighted Forecast</span>
        <strong style={{ fontVariantNumeric: 'tabular-nums' }}>{formatINR(computedStats.weighted_value_inr)}</strong>
      </div>
      <div className="stat-strip-item">
        <span className="stat-strip-label">Won Value</span>
        <strong style={{ fontVariantNumeric: 'tabular-nums' }}>{formatINR(computedStats.won_value_inr)}</strong>
      </div>
      <div className="stat-strip-item">
        <span className="stat-strip-label">Active Deals</span>
        <strong style={{ fontVariantNumeric: 'tabular-nums' }}>{computedStats.open_count}</strong>
      </div>
      <div className="stat-strip-item">
        <span className="stat-strip-label">Open Tasks</span>
        <strong style={{ fontVariantNumeric: 'tabular-nums' }}>
          {openTasksCount}
          {overdueTasksCount > 0 && (
            <span className="badge badge-danger">{overdueTasksCount} overdue</span>
          )}
        </strong>
      </div>
    </section>

    <div className="folder-tabs" role="tablist" aria-label="Pipeline views">
      <button
        type="button"
        role="tab"
        aria-selected={activeTab === 'board'}
        className={`folder-tab ${activeTab === 'board' ? 'active' : ''}`}
        onClick={() => setActiveTab('board')}
      >
        <Columns3 size={15} />
        Board
        <span className="badge badge-neutral">{visibleDeals.length}</span>
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={activeTab === 'list'}
        className={`folder-tab ${activeTab === 'list' ? 'active' : ''}`}
        onClick={() => setActiveTab('list')}
      >
        <List size={15} />
        List
        <span className="badge badge-neutral">{visibleDeals.length}</span>
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={activeTab === 'tasks'}
        className={`folder-tab ${activeTab === 'tasks' ? 'active' : ''}`}
        onClick={() => setActiveTab('tasks')}
      >
        <CheckSquare size={15} />
        Follow-Up Tasks
        <span className={`badge ${overdueTasksCount > 0 ? 'badge-danger' : 'badge-neutral'}`}>{openTasksCount}</span>
      </button>
    </div>

    <div className="folder-panel">
      {(activeTab === 'board' || activeTab === 'list') && (
        <>
          <div className="filter-row" style={{ marginBottom: 12 }}>
            <label className="search">
              <Search size={16} />
              <input
                value={q}
                onChange={(event) => setQ(event.target.value)}
                placeholder="Search deals, companies, contacts, or products…"
                aria-label="Search deals"
              />
            </label>
            <label className="select-filter">
              <UserRound size={15} />
              <select
                aria-label="Filter by owner"
                value={ownerFilter}
                onChange={(event) => setOwnerFilter(event.target.value)}
              >
                <option value="">All owners</option>
                {owners.map((owner) => (
                  <option key={owner} value={owner}>{owner}</option>
                ))}
              </select>
            </label>
          </div>

          <div className="filter-bar" role="group" aria-label="Filter by product line">
            <button
              type="button"
              className={`filter-chip ${productFilter === 'All' ? 'active' : ''}`}
              onClick={() => setProductFilter('All')}
            >
              All
            </button>
            {PRODUCT_LINES.map((line) => (
              <button
                key={line}
                type="button"
                className={`filter-chip ${productFilter === line ? 'active' : ''}`}
                onClick={() => setProductFilter(line)}
              >
                {line}
              </button>
            ))}
            <button
              type="button"
              className={`filter-chip ${staleOnly ? 'active' : ''}`}
              onClick={() => setStaleOnly((current) => !current)}
            >
              <AlertTriangle size={13} />
              Stale only{staleCount > 0 ? ` (${staleCount})` : ''}
            </button>
            {hasActiveFilters && (
              <button type="button" className="filter-clear" onClick={clearFilters}>
                Clear filters
              </button>
            )}
          </div>
        </>
      )}

      {activeTab === 'board' && (
        loading ? (
          <div className="panel"><div className="empty">Loading pipeline…</div></div>
        ) : (
          <div className="kanban-board" aria-label="Deal stages board">
            {stages.map((stage) => {
              const columnDeals = visibleDeals.filter((deal) => stage.aliases.includes(deal.stage))
              const columnTotal = columnDeals.reduce((sum, deal) => sum + Number(deal.value_inr || 0), 0)
              const isDropTarget = dragOverStage === stage.key

              return (
                <section
                  key={stage.key}
                  className="kanban-column"
                  aria-label={`${stage.label} stage`}
                  style={isDropTarget ? { borderColor: 'var(--amber)', background: '#fffcf4' } : undefined}
                  onDragOver={(event) => {
                    event.preventDefault()
                    if (dragOverStage !== stage.key) setDragOverStage(stage.key)
                  }}
                  onDragLeave={() => {
                    if (dragOverStage === stage.key) setDragOverStage(null)
                  }}
                  onDrop={(event) => handleDrop(event, stage.key)}
                >
                  <header className="kanban-column-head">
                    <div style={{ minWidth: 0 }}>
                      <h3>
                        {stage.label}
                        <span className="badge badge-neutral">{columnDeals.length}</span>
                      </h3>
                      <span className="kanban-column-total" style={{ fontVariantNumeric: 'tabular-nums' }}>
                        {formatINR(columnTotal)}
                      </span>
                    </div>
                    <button
                      type="button"
                      className="icon-button"
                      aria-label={`Add deal to ${stage.label}`}
                      title={`Add deal to ${stage.label}`}
                      onClick={() => openNewDeal(stage.key)}
                    >
                      <Plus size={16} />
                    </button>
                  </header>

                  <div className="kanban-cards">
                    {columnDeals.length ? columnDeals.map((deal) => {
                      const daysStale = staleDaysFor(deal)
                      const currentKey = stageByValue.get(deal.stage)?.key || stage.key
                      return (
                        <article
                          key={deal.id}
                          draggable
                          className={`kanban-card ${deal.is_stale ? 'stale' : ''}`}
                          onDragStart={(event) => {
                            setDragDealId(deal.id)
                            event.dataTransfer.setData('text/plain', String(deal.id))
                            event.dataTransfer.effectAllowed = 'move'
                          }}
                          onDragEnd={() => {
                            setDragDealId(null)
                            setDragOverStage(null)
                          }}
                          onClick={() => openEditDeal(deal)}
                        >
                          <div style={{ display: 'grid', gap: 3 }}>
                            <span className="kanban-card-title">{deal.title}</span>
                            <small style={{ color: 'var(--muted)', display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                              <Building2 size={12} />
                              {deal.company || deal.contact_name || 'No company linked'}
                              {deal.company && deal.contact_name ? ` · ${deal.contact_name}` : ''}
                            </small>
                          </div>

                          <div className="kanban-card-meta">
                            <span className="badge badge-neutral">
                              {deal.product_line || 'CAM'}{deal.seat_count ? ` · ${deal.seat_count} ${Number(deal.seat_count) === 1 ? 'seat' : 'seats'}` : ''}
                            </span>
                            <span className="kanban-card-value" style={{ fontVariantNumeric: 'tabular-nums' }}>{formatINR(deal.value_inr)}</span>
                          </div>

                          <div className="kanban-card-flags">
                            {deal.owner_name && (
                              <span className="badge badge-neutral">{deal.owner_name}</span>
                            )}
                            {deal.is_stale && (
                              <span className="badge badge-warning">Stale · {daysStale}d</span>
                            )}
                            {deal.stage === 'lost' && deal.lost_reason && (
                              <span className="badge badge-danger" title={deal.lost_reason}>
                                {deal.lost_reason.length > 26 ? `${deal.lost_reason.slice(0, 26)}…` : deal.lost_reason}
                              </span>
                            )}
                            {deal.expected_close_date && deal.stage !== 'won' && deal.stage !== 'lost' && (
                              <span style={{ fontSize: 11, color: 'var(--muted)', display: 'inline-flex', alignItems: 'center', gap: 3 }}>
                                <Calendar size={11} />
                                {formatDate(deal.expected_close_date)}
                              </span>
                            )}
                          </div>

                          <div
                            style={{ marginTop: 6, paddingTop: 6, borderTop: '1px solid var(--line)' }}
                            onClick={(event) => event.stopPropagation()}
                          >
                            <select
                              aria-label={`Move ${deal.title} to stage`}
                              value={currentKey}
                              disabled={busy}
                              style={{ minHeight: 30, padding: '3px 26px 3px 8px', fontSize: 12 }}
                              onChange={(event) => moveDealStage(deal, event.target.value)}
                            >
                              {stages.map((opt) => (
                                <option key={opt.key} value={opt.key}>{opt.label}</option>
                              ))}
                            </select>
                          </div>
                        </article>
                      )
                    }) : (
                      <div className="empty" style={{ padding: '24px 12px', fontSize: 12 }}>
                        No deals in {stage.label}
                      </div>
                    )}
                  </div>
                </section>
              )
            })}
          </div>
        )
      )}

      {activeTab === 'list' && (
        <section className="panel no-pad">
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Deal &amp; Company</th>
                  <th>Product &amp; Seats</th>
                  <th>Stage</th>
                  <th>Value (₹)</th>
                  <th>Owner</th>
                  <th>Expected Close</th>
                  <th>Health</th>
                </tr>
              </thead>
              <tbody>
                {visibleDeals.map((deal) => {
                  const stageMeta = stageByValue.get(deal.stage) || stages[0]
                  return (
                    <tr key={deal.id} className="clickable" onClick={() => openEditDeal(deal)}>
                      <td>
                        <strong>{deal.title}</strong>
                        <small>{deal.company || '—'}{deal.contact_name ? ` · ${deal.contact_name}` : ''}</small>
                      </td>
                      <td>
                        <span className="badge badge-neutral">{deal.product_line || 'CAM'}</span>
                        <small>{deal.seat_count || 1} {Number(deal.seat_count || 1) === 1 ? 'seat' : 'seats'}</small>
                      </td>
                      <td onClick={(event) => event.stopPropagation()}>
                        <select
                          aria-label={`Stage for ${deal.title}`}
                          value={stageMeta.key}
                          disabled={busy}
                          style={{ minHeight: 32, padding: '4px 28px 4px 8px', fontSize: 12, maxWidth: 165 }}
                          onChange={(event) => moveDealStage(deal, event.target.value)}
                        >
                          {stages.map((opt) => (
                            <option key={opt.key} value={opt.key}>{opt.label}</option>
                          ))}
                        </select>
                      </td>
                      <td style={{ fontVariantNumeric: 'tabular-nums' }}>
                        <strong>{formatINR(deal.value_inr)}</strong>
                        {deal.probability !== undefined && deal.probability !== null && (
                          <small>{deal.probability}% prob</small>
                        )}
                      </td>
                      <td>{deal.owner_name || 'Unassigned'}</td>
                      <td>{formatDate(deal.expected_close_date)}</td>
                      <td>
                        {deal.is_stale ? (
                          <span className="badge badge-warning">Stale · {staleDaysFor(deal)}d</span>
                        ) : deal.stage === 'won' ? (
                          <span className="badge badge-success">Closed Won</span>
                        ) : deal.stage === 'lost' ? (
                          <span className="badge badge-danger">{deal.lost_reason || 'Lost'}</span>
                        ) : (
                          <span className="badge badge-success">On track</span>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            {loading ? (
              <div className="empty">Loading deals…</div>
            ) : !visibleDeals.length && (
              <div className="empty">No deals match these filters.</div>
            )}
          </div>
        </section>
      )}

      {activeTab === 'tasks' && (
        <div style={{ display: 'grid', gap: 16 }}>
          <form className="panel" onSubmit={createStandaloneTask} style={{ display: 'grid', gap: 12 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12 }}>
              <strong style={{ fontSize: 14 }}>+ New Follow-Up Task</strong>
              <span style={{ fontSize: 12, color: 'var(--muted)' }}>Link to a deal or contact to keep every opportunity moving.</span>
            </div>
            <div className="pipeline-task-row-1">
              <label>
                Task title
                <input
                  required
                  value={newTask.title}
                  onChange={(event) => setNewTask((current) => ({ ...current, title: event.target.value }))}
                  placeholder="e.g., Send revised PowerMill 5-axis quote"
                />
              </label>
              <label>
                Type
                <select
                  value={newTask.task_type}
                  onChange={(event) => setNewTask((current) => ({ ...current, task_type: event.target.value }))}
                >
                  {TASK_TYPES.map((type) => (
                    <option key={type.value} value={type.value}>{type.label}</option>
                  ))}
                </select>
              </label>
              <label>
                Due date &amp; time
                <input
                  type="datetime-local"
                  value={newTask.due_at}
                  onChange={(event) => setNewTask((current) => ({ ...current, due_at: event.target.value }))}
                />
              </label>
              <label>
                Priority
                <select
                  value={newTask.priority}
                  onChange={(event) => setNewTask((current) => ({ ...current, priority: event.target.value }))}
                >
                  {TASK_PRIORITIES.map((priority) => (
                    <option key={priority.value} value={priority.value}>{priority.label}</option>
                  ))}
                </select>
              </label>
            </div>
            <div className="pipeline-task-row-2">
              <label>
                Assigned to
                <input
                  value={newTask.assigned_to}
                  onChange={(event) => setNewTask((current) => ({ ...current, assigned_to: event.target.value }))}
                  placeholder="Sales rep name"
                />
              </label>
              <label>
                Deal (optional)
                <select
                  value={newTask.deal_id}
                  onChange={(event) => setNewTask((current) => ({ ...current, deal_id: event.target.value }))}
                >
                  <option value="">No linked deal</option>
                  {deals.map((deal) => (
                    <option key={deal.id} value={deal.id}>{deal.title}{deal.company ? ` · ${deal.company}` : ''}</option>
                  ))}
                </select>
              </label>
              <label>
                Contact (optional)
                <select
                  value={newTask.contact_id}
                  onChange={(event) => setNewTask((current) => ({ ...current, contact_id: event.target.value }))}
                >
                  <option value="">No linked contact</option>
                  {contacts.map((contact) => (
                    <option key={contact.id} value={contact.id}>{contact.name}{contact.company ? ` · ${contact.company}` : ''}</option>
                  ))}
                </select>
              </label>
              <button type="submit" className="primary-button" disabled={busy || !newTask.title.trim()}>
                <Plus size={15} />
                Add Task
              </button>
            </div>
          </form>

          <div className="filter-bar" role="group" aria-label="Filter follow-up tasks">
            <button
              type="button"
              className={`filter-chip ${taskFilter === 'overdue' ? 'active' : ''}`}
              onClick={() => setTaskFilter('overdue')}
            >
              Overdue ({overdueTasksCount})
            </button>
            <button
              type="button"
              className={`filter-chip ${taskFilter === 'open' ? 'active' : ''}`}
              onClick={() => setTaskFilter('open')}
            >
              Open ({openTasksCount})
            </button>
            <button
              type="button"
              className={`filter-chip ${taskFilter === 'done' ? 'active' : ''}`}
              onClick={() => setTaskFilter('done')}
            >
              Completed ({completedTasksCount})
            </button>
            <button
              type="button"
              className={`filter-chip ${taskFilter === 'all' ? 'active' : ''}`}
              onClick={() => setTaskFilter('all')}
            >
              All ({tasks.length})
            </button>
          </div>

          <section className="panel no-pad">
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 44 }}>Done</th>
                    <th>Task</th>
                    <th>Type &amp; Priority</th>
                    <th>Linked Deal / Contact</th>
                    <th>Due</th>
                    <th>Owner</th>
                    <th style={{ width: 56 }}></th>
                  </tr>
                </thead>
                <tbody>
                  {filteredTasks.map((task) => {
                    const overdue = isTaskOverdue(task)
                    const priorityMeta = TASK_PRIORITIES.find((item) => item.value === task.priority) || TASK_PRIORITIES[1]
                    const typeMeta = TASK_TYPES.find((item) => item.value === task.task_type)
                    const linkedDeal = deals.find((deal) => Number(deal.id) === Number(task.deal_id))
                    const linkedContact = contacts.find((contact) => Number(contact.id) === Number(task.contact_id))

                    return (
                      <tr key={task.id}>
                        <td>
                          <input
                            type="checkbox"
                            aria-label={`Mark ${task.title} as ${task.status === 'done' ? 'open' : 'complete'}`}
                            checked={task.status === 'done'}
                            disabled={busy}
                            style={{ width: 18, height: 18, minHeight: 18, cursor: 'pointer' }}
                            onChange={() => toggleTaskStatus(task)}
                          />
                        </td>
                        <td>
                          <strong style={task.status === 'done' ? { textDecoration: 'line-through', color: 'var(--muted)' } : undefined}>
                            {task.title}
                          </strong>
                        </td>
                        <td>
                          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                            <span className="badge badge-neutral">{typeMeta?.label || task.task_type || 'Follow-up'}</span>
                            <span className={`badge ${priorityMeta.badge}`}>{priorityMeta.label}</span>
                          </div>
                        </td>
                        <td>
                          {linkedDeal ? (
                            <button
                              type="button"
                              className="table-link"
                              onClick={() => openEditDeal(linkedDeal)}
                            >
                              <strong>{linkedDeal.title}</strong>
                              {linkedContact && <small>{linkedContact.name}</small>}
                            </button>
                          ) : (
                            <span>{task.deal_title || linkedContact?.name || task.contact_name || '—'}</span>
                          )}
                        </td>
                        <td>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                            <span>{formatDateTime(task.due_at)}</span>
                            {overdue && <span className="badge badge-danger">Overdue</span>}
                          </div>
                        </td>
                        <td>{task.assigned_to || '—'}</td>
                        <td>
                          <button
                            type="button"
                            className="icon-button"
                            aria-label={`Delete task ${task.title}`}
                            onClick={() => setDeleteTaskTarget(task)}
                          >
                            <Trash2 size={15} />
                          </button>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
              {!filteredTasks.length && (
                <div className="empty">No follow-up tasks in this view.</div>
              )}
            </div>
          </section>
        </div>
      )}
    </div>

    {drawerOpen && (
      <div className="drawer-backdrop" onClick={closeDrawer}>
        <aside className="drawer" role="dialog" aria-modal="true" aria-label={editingDeal ? 'Edit deal' : 'New deal'} onClick={(event) => event.stopPropagation()}>
          <button type="button" className="drawer-close" aria-label="Close deal details" onClick={closeDrawer}>
            <X size={18} />
          </button>
          <span className="eyebrow">{editingDeal ? `DEAL #${editingDeal.id}` : 'NEW OPPORTUNITY'}</span>
          <h2>{editingDeal ? editingDeal.title : 'Create deal'}</h2>
          {error && <div className="alert error" role="alert">{error}</div>}
          {notice && <div className="alert success" role="status">{notice}</div>}

          <form className="template-form" onSubmit={saveDeal}>
            <label>
              Deal title
              <input
                required
                value={dealDraft.title}
                onChange={(event) => setDealDraft((current) => ({ ...current, title: event.target.value }))}
                placeholder="e.g., PowerMill Ultimate — 3 Seats"
              />
            </label>

            <div className="detail-grid">
              <label>
                Company
                <input
                  value={dealDraft.company}
                  onChange={(event) => setDealDraft((current) => ({ ...current, company: event.target.value }))}
                  placeholder="Account / Factory name"
                />
              </label>
              <label>
                Linked contact
                <select
                  value={dealDraft.contact_id}
                  onChange={(event) => handleContactSelect(event.target.value)}
                >
                  <option value="">No contact selected</option>
                  {contacts.map((contact) => (
                    <option key={contact.id} value={contact.id}>
                      {contact.name}{contact.company ? ` · ${contact.company}` : ''} ({contact.phone})
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <div className="detail-grid">
              <label>
                Product line
                <select
                  value={dealDraft.product_line}
                  onChange={(event) => setDealDraft((current) => ({ ...current, product_line: event.target.value }))}
                >
                  {PRODUCT_LINES.map((line) => (
                    <option key={line} value={line}>{line}</option>
                  ))}
                  <option value="Other">Other</option>
                </select>
              </label>
              <label>
                Seat count
                <input
                  type="number"
                  min="1"
                  step="1"
                  value={dealDraft.seat_count}
                  onChange={(event) => setDealDraft((current) => ({ ...current, seat_count: event.target.value }))}
                />
              </label>
            </div>

            <div className="detail-grid">
              <label>
                Deal value (₹)
                <input
                  type="number"
                  min="0"
                  step="1000"
                  value={dealDraft.value_inr}
                  onChange={(event) => setDealDraft((current) => ({ ...current, value_inr: event.target.value }))}
                  placeholder="e.g., 450000"
                />
              </label>
              <label>
                Stage
                <select
                  value={dealDraft.stage}
                  onChange={(event) => handleStageDraftChange(event.target.value)}
                >
                  {stages.map((stage) => (
                    <option key={stage.key} value={stage.key}>{stage.label}</option>
                  ))}
                </select>
              </label>
            </div>

            <div className="detail-grid">
              <label>
                Probability (%)
                <input
                  type="number"
                  min="0"
                  max="100"
                  value={dealDraft.probability}
                  onChange={(event) => setDealDraft((current) => ({ ...current, probability: event.target.value }))}
                />
              </label>
              <label>
                Owner
                <input
                  value={dealDraft.owner_name}
                  onChange={(event) => setDealDraft((current) => ({ ...current, owner_name: event.target.value }))}
                  placeholder="Sales engineer name"
                />
              </label>
            </div>

            <label>
              Expected close date
              <input
                type="date"
                value={dealDraft.expected_close_date}
                onChange={(event) => setDealDraft((current) => ({ ...current, expected_close_date: event.target.value }))}
              />
            </label>

            {dealDraft.stage === 'lost' && (
              <label>
                Lost reason
                <input
                  value={dealDraft.lost_reason}
                  onChange={(event) => setDealDraft((current) => ({ ...current, lost_reason: event.target.value }))}
                  placeholder="Why was this deal lost?"
                />
              </label>
            )}

            <label>
              Notes
              <textarea
                rows="3"
                value={dealDraft.notes}
                onChange={(event) => setDealDraft((current) => ({ ...current, notes: event.target.value }))}
                placeholder="Machine types, post-processor requirements, competitor context, next steps…"
              />
            </label>

            <div className="page-actions" style={{ justifyContent: 'space-between' }}>
              <div className="page-actions">
                <button type="submit" className="primary-button" disabled={busy}>
                  <Briefcase size={15} />
                  {editingDeal ? 'Save changes' : 'Create deal'}
                </button>
                <button type="button" className="secondary-button" onClick={closeDrawer}>
                  Cancel
                </button>
              </div>
              {editingDeal && (
                <button
                  type="button"
                  className="danger-button"
                  disabled={busy}
                  onClick={() => setDeleteDealTarget(editingDeal)}
                >
                  <Trash2 size={15} />
                  Delete
                </button>
              )}
            </div>
          </form>

          {editingDeal && (
            <section style={{ marginTop: 24, paddingTop: 18, borderTop: '1px solid var(--line)', display: 'grid', gap: 12 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <h3 style={{ margin: 0, fontSize: 14 }}>Follow-Up Tasks</h3>
                <span className="badge badge-neutral">
                  {drawerTasks.filter((task) => task.status !== 'done').length} open
                </span>
              </div>

              {drawerTasks.length ? (
                <div style={{ display: 'grid', gap: 8 }}>
                  {drawerTasks.map((task) => {
                    const overdue = isTaskOverdue(task)
                    return (
                      <div
                        key={task.id}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 10,
                          padding: '9px 11px',
                          border: '1px solid var(--line)',
                          borderRadius: 9,
                        }}
                      >
                        <label style={{ display: 'flex', alignItems: 'center', gap: 9, margin: 0, cursor: 'pointer', flex: 1 }}>
                          <input
                            type="checkbox"
                            checked={task.status === 'done'}
                            disabled={busy}
                            style={{ width: 17, height: 17, minHeight: 17 }}
                            onChange={() => toggleTaskStatus(task)}
                          />
                          <span style={{ display: 'grid', gap: 2 }}>
                            <strong style={task.status === 'done' ? { textDecoration: 'line-through', color: 'var(--muted)' } : undefined}>
                              {task.title}
                            </strong>
                            <small style={{ color: 'var(--muted)', display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                              <Clock3 size={11} />
                              {formatDateTime(task.due_at)}
                              {overdue && <span className="badge badge-danger">Overdue</span>}
                            </small>
                          </span>
                        </label>
                        <button
                          type="button"
                          className="icon-button"
                          aria-label={`Delete task ${task.title}`}
                          onClick={() => setDeleteTaskTarget(task)}
                        >
                          <Trash2 size={14} />
                        </button>
                      </div>
                    )
                  })}
                </div>
              ) : (
                <p className="muted" style={{ margin: 0, fontSize: 12 }}>No tasks linked to this deal yet.</p>
              )}

              <form onSubmit={createDrawerTask} style={{ display: 'grid', gap: 8, paddingTop: 6 }}>
                <input
                  value={drawerTaskTitle}
                  onChange={(event) => setDrawerTaskTitle(event.target.value)}
                  placeholder="Add a follow-up task for this deal…"
                  aria-label="New deal follow-up task"
                />
                <div className="drawer-task-grid">
                  <select value={drawerTaskType} onChange={(event) => setDrawerTaskType(event.target.value)} aria-label="Task type">
                    {TASK_TYPES.map((type) => <option key={type.value} value={type.value}>{type.label}</option>)}
                  </select>
                  <select value={drawerTaskPriority} onChange={(event) => setDrawerTaskPriority(event.target.value)} aria-label="Task priority">
                    {TASK_PRIORITIES.map((priority) => <option key={priority.value} value={priority.value}>{priority.label}</option>)}
                  </select>
                  <div className="drawer-task-grid-actions">
                    <input
                      type="datetime-local"
                      value={drawerTaskDue}
                      onChange={(event) => setDrawerTaskDue(event.target.value)}
                      aria-label="Task due date"
                    />
                    <button type="submit" className="secondary-button" disabled={busy || !drawerTaskTitle.trim()}>
                      <Plus size={14} />
                      Add
                    </button>
                  </div>
                </div>
              </form>
            </section>
          )}
        </aside>
      </div>
    )}

    {lostModal && (
      <>
        <div className="dialog-overlay" onClick={() => setLostModal(null)} />
        <div
          className="confirm-dialog"
          role="dialog"
          aria-modal="true"
          aria-label="Lost reason"
          onClick={(event) => event.stopPropagation()}
        >
          <span className="eyebrow">CLOSE DEAL AS LOST</span>
          <h2>Why was “{lostModal.deal.title}” lost?</h2>
          <p>Capture the primary reason so your team can spot pricing or competitor patterns.</p>
          {error && <div className="alert error" role="alert">{error}</div>}
          <form onSubmit={confirmMarkLost} style={{ display: 'grid', gap: 12 }}>
            <div className="filter-bar" role="radiogroup" aria-label="Lost reason options">
              {LOST_REASONS.map((reason) => (
                <button
                  key={reason}
                  type="button"
                  role="radio"
                  aria-checked={lostReason === reason}
                  className={`filter-chip ${lostReason === reason ? 'active' : ''}`}
                  onClick={() => setLostReason(reason)}
                >
                  {reason}
                </button>
              ))}
            </div>
            <label style={{ margin: 0 }}>
              Additional note (optional)
              <textarea
                rows="2"
                value={lostNote}
                onChange={(event) => setLostNote(event.target.value)}
                placeholder="Competitor quoted lower, postponed to next quarter, etc."
              />
            </label>
            <div className="dialog-actions" style={{ marginTop: 8 }}>
              <button type="button" className="secondary-button" disabled={busy} onClick={() => setLostModal(null)}>
                Cancel
              </button>
              <button type="submit" className="danger-button" disabled={busy}>
                {busy ? 'Saving…' : 'Mark as Lost'}
              </button>
            </div>
          </form>
        </div>
      </>
    )}

    <ConfirmDialog
      open={Boolean(deleteDealTarget)}
      onOpenChange={(open) => { if (!open) setDeleteDealTarget(null) }}
      title="Delete deal?"
      description={deleteDealTarget ? `Remove "${deleteDealTarget.title}" from the pipeline? This cannot be undone.` : ''}
      confirmLabel="Delete deal"
      onConfirm={confirmDeleteDeal}
      busy={busy}
    />

    <ConfirmDialog
      open={Boolean(deleteTaskTarget)}
      onOpenChange={(open) => { if (!open) setDeleteTaskTarget(null) }}
      title="Delete follow-up task?"
      description={deleteTaskTarget ? `Delete "${deleteTaskTarget.title}"?` : ''}
      confirmLabel="Delete task"
      onConfirm={confirmDeleteTask}
      busy={busy}
    />
  </>
}
