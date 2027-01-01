import '@xyflow/react/dist/style.css'
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  addEdge,
  useEdgesState,
  useNodesState,
} from '@xyflow/react'
import {
  Archive,
  Bot,
  CheckCircle2,
  Clock3,
  Copy,
  FileText,
  FlaskConical,
  GitBranch,
  Hand,
  Loader2,
  MessageSquareReply,
  MousePointerClick,
  Play,
  Plus,
  RotateCcw,
  Save,
  Send,
  Sparkles,
  Split,
  Square,
  Trash2,
  UserRoundPen,
  X,
  XCircle,
  Zap,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import api from '../api'
import ConfirmDialog from '../components/ConfirmDialog'
import Drawer from '../components/Drawer'
import { PageTitle, Status } from './Dashboard'

const nodeCatalog = [
  ['reply_router', 'Reply router', MessageSquareReply],
  ['wait_reply', 'Wait for reply', MousePointerClick],
  ['send_text', 'Send text', Send],
  ['send_buttons', 'Send buttons', Split],
  ['send_template', 'Send template', FileText],
  ['condition', 'Condition', GitBranch],
  ['delay', 'Delay', Clock3],
  ['update_contact', 'Update contact', UserRoundPen],
  ['handoff', 'Human handoff', Hand],
  ['end', 'End', Square],
]

const TRIGGER_OPTIONS = [
  { value: 'campaign', label: 'Campaign Reply' },
  { value: 'keyword', label: 'Keyword Match' },
  { value: 'first_inbound', label: 'First-Time Inbound Lead' },
  { value: 'manual', label: 'Manual Launch (Inbox)' },
]

const TRIGGER_LABELS = Object.fromEntries(TRIGGER_OPTIONS.map((item) => [item.value, item.label]))

const labels = Object.fromEntries([['start', 'Flow entry'], ...nodeCatalog.map(([type, label]) => [type, label])])
const icons = Object.fromEntries([['start', Play], ...nodeCatalog.map(([type, , Icon]) => [type, Icon])])

function normalizeTriggerConfig(triggerType = 'campaign', raw = {}) {
  const cfg = raw && typeof raw === 'object' ? raw : {}
  const keywords = Array.isArray(cfg.keywords)
    ? cfg.keywords.map((item) => String(item).trim()).filter(Boolean)
    : []
  const matchMode = ['contains', 'exact', 'starts_with'].includes(cfg.match_mode) ? cfg.match_mode : 'contains'
  const defaultCooldown = triggerType === 'first_inbound' ? 1440 : 60
  const parsedCooldown = Number(cfg.cooldown_minutes)
  const cooldownMinutes = Number.isFinite(parsedCooldown) && parsedCooldown >= 0 ? parsedCooldown : defaultCooldown
  return {
    keywords,
    match_mode: matchMode,
    cooldown_minutes: cooldownMinutes,
  }
}

function normalizeFlowMeta(flow = {}) {
  const triggerType = TRIGGER_LABELS[flow.trigger_type] ? flow.trigger_type : 'campaign'
  const parsedPriority = Number(flow.priority)
  const priority = Number.isFinite(parsedPriority) && parsedPriority >= 1 && parsedPriority <= 1000 ? parsedPriority : 100
  return {
    ...flow,
    trigger_type: triggerType,
    trigger_config: normalizeTriggerConfig(triggerType, flow.trigger_config),
    priority,
  }
}

function triggerBadgeText(flow) {
  const type = flow?.trigger_type || 'campaign'
  const base = TRIGGER_LABELS[type] || 'Campaign Reply'
  if (type === 'keyword') {
    const kws = Array.isArray(flow?.trigger_config?.keywords) ? flow.trigger_config.keywords.filter(Boolean) : []
    if (kws.length) {
      const preview = kws.slice(0, 3).join(', ')
      return `${base}: ${preview}${kws.length > 3 ? ` +${kws.length - 3}` : ''}`
    }
  }
  return base
}

const blankGraph = () => ({
  nodes: [
    { id: 'start', type: 'start', position: { x: 80, y: 60 }, config: {} },
    { id: 'reply', type: 'reply_router', position: { x: 80, y: 230 }, config: { choices: [{ key: 'yes', label: 'Yes', aliases: ['yes', 'y'] }, { key: 'no', label: 'No', aliases: ['no', 'n'] }] } },
    { id: 'yes_end', type: 'end', position: { x: -60, y: 440 }, config: {} },
    { id: 'no_end', type: 'end', position: { x: 240, y: 440 }, config: {} },
  ],
  edges: [
    { id: 'start_reply', source: 'start', target: 'reply', source_handle: 'default' },
    { id: 'reply_yes', source: 'reply', target: 'yes_end', source_handle: 'yes' },
    { id: 'reply_no', source: 'reply', target: 'no_end', source_handle: 'no' },
  ],
})

const STARTER_TEMPLATES = [
  {
    key: 'keyword_price_brochure',
    title: 'Keyword Price/Brochure Auto-Reply',
    summary: 'Triggers when a lead texts price, quotation, or brochure and routes them automatically.',
    name: 'Keyword Price & Brochure Reply',
    description: 'Auto-replies when inbound messages ask for pricing, quotations, or product brochures.',
    trigger_type: 'keyword',
    trigger_config: {
      keywords: ['price', 'quote', 'quotation', 'brochure', 'catalog'],
      match_mode: 'contains',
      cooldown_minutes: 60,
    },
    priority: 50,
    buildGraph: () => ({
      nodes: [
        { id: 'start', type: 'start', position: { x: 180, y: 40 }, config: {} },
        {
          id: 'menu',
          type: 'send_buttons',
          position: { x: 180, y: 180 },
          config: {
            text: 'Hi {{name}}! Thanks for reaching out to Mechman. How can we help you today?',
            choices: [
              { key: 'brochure', label: 'Get Brochure', aliases: ['brochure', 'catalog', 'pdf'] },
              { key: 'quote', label: 'Request Quote', aliases: ['quote', 'price', 'pricing'] },
              { key: 'engineer', label: 'Talk to Engineer', aliases: ['human', 'engineer', 'call'] },
            ],
            save_as: 'enquiry_intent',
          },
        },
        {
          id: 'brochure_msg',
          type: 'send_text',
          position: { x: -80, y: 360 },
          config: { text: 'Sure {{name}}! Reply with the machine or CAM software name and our team will share the exact brochure right away.' },
        },
        {
          id: 'qualify_quote',
          type: 'update_contact',
          position: { x: 180, y: 360 },
          config: { field: 'lead_stage', value: 'qualified' },
        },
        {
          id: 'quote_msg',
          type: 'send_text',
          position: { x: 180, y: 490 },
          config: { text: 'We have marked your quote request as priority. Please share your company name and requirement so an engineer can send pricing.' },
        },
        {
          id: 'handoff_eng',
          type: 'handoff',
          position: { x: 440, y: 360 },
          config: { reason: 'Customer requested engineer assistance from keyword flow' },
        },
        { id: 'end_done', type: 'end', position: { x: 60, y: 630 }, config: {} },
      ],
      edges: [
        { id: 'e_start_menu', source: 'start', target: 'menu', source_handle: 'default' },
        { id: 'e_menu_brochure', source: 'menu', target: 'brochure_msg', source_handle: 'brochure' },
        { id: 'e_menu_quote', source: 'menu', target: 'qualify_quote', source_handle: 'quote' },
        { id: 'e_menu_eng', source: 'menu', target: 'handoff_eng', source_handle: 'engineer' },
        { id: 'e_menu_fallback', source: 'menu', target: 'handoff_eng', source_handle: 'fallback' },
        { id: 'e_brochure_end', source: 'brochure_msg', target: 'end_done', source_handle: 'default' },
        { id: 'e_qualify_quote', source: 'qualify_quote', target: 'quote_msg', source_handle: 'default' },
        { id: 'e_quote_end', source: 'quote_msg', target: 'end_done', source_handle: 'default' },
      ],
    }),
  },
  {
    key: 'first_time_lead',
    title: 'First-Time Lead Qualifier',
    summary: 'Greets first-time inbound leads, captures their requirement into CRM notes, and qualifies them.',
    name: 'First-Time Lead Qualifier',
    description: 'Welcomes new inbound WhatsApp leads and saves their technical requirement to CRM.',
    trigger_type: 'first_inbound',
    trigger_config: {
      keywords: [],
      match_mode: 'contains',
      cooldown_minutes: 1440,
    },
    priority: 80,
    buildGraph: () => ({
      nodes: [
        { id: 'start', type: 'start', position: { x: 140, y: 40 }, config: {} },
        {
          id: 'welcome',
          type: 'send_text',
          position: { x: 140, y: 170 },
          config: { text: 'Welcome to Mechman! Which CAM software, CNC workflow, or technical demo are you exploring today?' },
        },
        {
          id: 'capture',
          type: 'wait_reply',
          position: { x: 140, y: 310 },
          config: { save_as: 'requirement', timeout_minutes: 120 },
        },
        {
          id: 'save_note',
          type: 'update_contact',
          position: { x: 40, y: 460 },
          config: { field: 'notes', value: 'Initial WhatsApp enquiry: {{requirement}}', append: true },
        },
        {
          id: 'confirm',
          type: 'send_text',
          position: { x: 40, y: 590 },
          config: { text: 'Thank you, {{name}}! Our technical specialist has noted your requirement and will reply shortly.' },
        },
        { id: 'end_lead', type: 'end', position: { x: 140, y: 720 }, config: {} },
      ],
      edges: [
        { id: 'e_s_w', source: 'start', target: 'welcome', source_handle: 'default' },
        { id: 'e_w_c', source: 'welcome', target: 'capture', source_handle: 'default' },
        { id: 'e_c_n', source: 'capture', target: 'save_note', source_handle: 'reply' },
        { id: 'e_c_t', source: 'capture', target: 'end_lead', source_handle: 'timeout' },
        { id: 'e_n_cf', source: 'save_note', target: 'confirm', source_handle: 'default' },
        { id: 'e_cf_e', source: 'confirm', target: 'end_lead', source_handle: 'default' },
      ],
    }),
  },
  {
    key: 'campaign_followup',
    title: 'Campaign Quick-Reply Follow-Up',
    summary: 'Routes replies to broadcast templates into Qualified leads or polite opt-out handling.',
    name: 'Campaign Quick-Reply Follow-Up',
    description: 'Follows up automatically when contacts tap Interested or Not Now on a WhatsApp campaign.',
    trigger_type: 'campaign',
    trigger_config: {
      keywords: [],
      match_mode: 'contains',
      cooldown_minutes: 60,
    },
    priority: 100,
    buildGraph: () => ({
      nodes: [
        { id: 'start', type: 'start', position: { x: 140, y: 40 }, config: {} },
        {
          id: 'router',
          type: 'reply_router',
          position: { x: 140, y: 180 },
          config: {
            choices: [
              { key: 'interested', label: 'Interested', aliases: ['interested', 'demo', 'details', 'info'] },
              { key: 'later', label: 'Not now', aliases: ['not now', 'later', 'stop'] },
            ],
          },
        },
        {
          id: 'mark_qualified',
          type: 'update_contact',
          position: { x: -40, y: 360 },
          config: { field: 'lead_stage', value: 'qualified' },
        },
        {
          id: 'send_details',
          type: 'send_text',
          position: { x: -40, y: 490 },
          config: { text: 'Great, {{name}}! Reply with a convenient time for a 15-minute walkthrough and our engineer will confirm your slot.' },
        },
        {
          id: 'send_polite',
          type: 'send_text',
          position: { x: 260, y: 360 },
          config: { text: 'No problem at all, {{name}}. Message us anytime if you need help with CAM or CNC tooling.' },
        },
        { id: 'handoff_other', type: 'handoff', position: { x: 480, y: 360 }, config: { reason: 'Custom campaign reply requires human review' } },
        { id: 'end_flow', type: 'end', position: { x: 120, y: 630 }, config: {} },
      ],
      edges: [
        { id: 'e_start_r', source: 'start', target: 'router', source_handle: 'default' },
        { id: 'e_r_int', source: 'router', target: 'mark_qualified', source_handle: 'interested' },
        { id: 'e_r_lat', source: 'router', target: 'send_polite', source_handle: 'later' },
        { id: 'e_r_fb', source: 'router', target: 'handoff_other', source_handle: 'fallback' },
        { id: 'e_mq_sd', source: 'mark_qualified', target: 'send_details', source_handle: 'default' },
        { id: 'e_sd_end', source: 'send_details', target: 'end_flow', source_handle: 'default' },
        { id: 'e_sp_end', source: 'send_polite', target: 'end_flow', source_handle: 'default' },
      ],
    }),
  },
]

function defaultConfig(type) {
  if (type === 'reply_router') return { choices: [{ key: 'yes', label: 'Yes', aliases: ['yes'] }, { key: 'no', label: 'No', aliases: ['no'] }] }
  if (type === 'wait_reply') return {}
  if (type === 'send_text') return { text: 'Thanks for replying, {{name}}.' }
  if (type === 'send_buttons') return { text: 'Choose an option:', choices: [{ key: 'continue', label: 'Continue', aliases: ['continue'] }] }
  if (type === 'send_template') return { template_id: '', parameters: [] }
  if (type === 'condition') return { field: 'last_reply_choice', operator: 'equals', value: 'yes' }
  if (type === 'delay') return { minutes: 5 }
  if (type === 'update_contact') return { field: 'lead_stage', value: 'qualified' }
  if (type === 'handoff') return { reason: 'Customer requested help' }
  return {}
}

function outputHandles(stepType, config) {
  if (['end', 'handoff'].includes(stepType)) return []
  if (['reply_router', 'send_buttons'].includes(stepType)) {
    return [...(config.choices || []).map((choice) => ({ id: choice.key, label: choice.label })), { id: 'fallback', label: 'Other' }, ...(config.timeout_minutes ? [{ id: 'timeout', label: 'Timeout' }] : [])]
  }
  if (stepType === 'wait_reply') return [{ id: 'reply', label: 'Reply' }, ...(config.timeout_minutes ? [{ id: 'timeout', label: 'Timeout' }] : [])]
  if (stepType === 'condition') return [{ id: 'true', label: 'Yes' }, { id: 'false', label: 'No' }]
  return [{ id: 'default', label: '' }]
}

function FlowStepNode({ data, selected }) {
  const Icon = icons[data.stepType] || Bot
  const handles = outputHandles(data.stepType, data.config || {})
  return <div className={`flow-node ${selected ? 'selected' : ''}`}>
    {data.stepType !== 'start' && <Handle type="target" position={Position.Top} />}
    <span className="flow-node-icon"><Icon size={16} /></span>
    <span><strong>{labels[data.stepType]}</strong><small>{summary(data.stepType, data.config || {})}</small></span>
    {!!handles.length && <div className="flow-node-outputs">{handles.map((handle, index) => <span key={handle.id} style={{ left: `${((index + 1) / (handles.length + 1)) * 100}%` }}><em>{handle.label}</em><Handle id={handle.id} type="source" position={Position.Bottom} /></span>)}</div>}
  </div>
}

function summary(type, config) {
  if (type === 'reply_router') return `${config.choices?.length || 0} reply branches${config.save_as ? ` → ${config.save_as}` : ''}`
  if (type === 'wait_reply') return `${config.timeout_minutes ? `${config.timeout_minutes} min timeout` : 'No timeout'}${config.save_as ? ` → ${config.save_as}` : ''}`
  if (type === 'send_text' || type === 'send_buttons') return config.text || 'Write a message'
  if (type === 'send_template') return config.template_id ? `Template #${config.template_id}` : 'Choose approved template'
  if (type === 'condition') return `${config.field || 'variable'} ${config.operator || 'equals'} ${config.value || ''}`
  if (type === 'delay') return `${config.minutes || 0} minutes`
  if (type === 'update_contact') return `${config.field || 'field'} = ${config.value || ''}`
  if (type === 'handoff') return config.reason || 'Pause automation'
  if (type === 'start') return 'Entry point for this flow'
  return 'Complete execution'
}

const nodeTypes = { flowStep: FlowStepNode }

function toCanvas(graph) {
  return {
    nodes: graph.nodes.map((node) => ({ id: node.id, type: 'flowStep', position: node.position, deletable: node.type !== 'start', data: { stepType: node.type, config: node.config || {} } })),
    edges: graph.edges.map((edge) => ({ id: edge.id, source: edge.source, target: edge.target, sourceHandle: edge.source_handle || 'default', markerEnd: { type: MarkerType.ArrowClosed } })),
  }
}

function fromCanvas(nodes, edges) {
  return {
    nodes: nodes.map((node) => ({ id: node.id, type: node.data.stepType, position: node.position, config: node.data.config || {} })),
    edges: edges.map((edge) => ({ id: edge.id, source: edge.source, target: edge.target, source_handle: edge.sourceHandle || 'default' })),
  }
}

function editorSnapshot(flow, graph) {
  const normalized = normalizeFlowMeta(flow)
  function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical)
    if (value && typeof value === 'object') {
      return Object.fromEntries(
        Object.keys(value).sort().map((key) => [key, canonical(value[key])]),
      )
    }
    return value
  }
  return JSON.stringify(canonical({
    name: normalized.name || '',
    description: normalized.description || '',
    trigger_type: normalized.trigger_type,
    trigger_config: normalized.trigger_config,
    priority: normalized.priority,
    graph,
  }))
}

const templateVarCount = (template) => Math.max(
  0,
  ...[...(template?.body?.matchAll(/\{\{(\d+)\}\}/g) || [])].map((match) => Number(match[1])),
)

export default function DmFlows() {
  const [flows, setFlows] = useState([])
  const [approvedTemplates, setApprovedTemplates] = useState([])
  const [draft, setDraft] = useState(null)
  const [nodes, setNodes, onNodesChange] = useNodesState([])
  const [edges, setEdges, onEdgesChange] = useEdgesState([])
  const [selectedId, setSelectedId] = useState(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [savedSnapshot, setSavedSnapshot] = useState('')
  const [archiveConfirm, setArchiveConfirm] = useState(false)

  // Simulator state
  const [simOpen, setSimOpen] = useState(false)
  const [simReplies, setSimReplies] = useState([])
  const [simInput, setSimInput] = useState('')
  const [simResult, setSimResult] = useState(null)
  const [simBusy, setSimBusy] = useState(false)

  // Execution trace drawer state
  const [executionDetail, setExecutionDetail] = useState(null)
  const [executionBusy, setExecutionBusy] = useState(false)

  const selected = nodes.find((node) => node.id === selectedId)
  const executions = draft?.executions || []
  const currentSnapshot = useMemo(
    () => draft ? editorSnapshot(draft, fromCanvas(nodes, edges)) : '',
    [draft, nodes, edges],
  )
  const hasUnsavedChanges = Boolean(draft && currentSnapshot !== savedSnapshot)

  async function load() {
    setLoading(true); setError('')
    try { const { data } = await api.get('/api/dm-flows'); setFlows(data) }
    catch (requestError) { setError(requestError.response?.data?.detail || 'DM flows could not be loaded.') }
    finally { setLoading(false) }
  }
  useEffect(() => {
    load()
    api.get('/api/templates')
      .then(({ data }) => {
        if (Array.isArray(data)) {
          setApprovedTemplates(data.filter((item) => String(item.status || '').toUpperCase() === 'APPROVED'))
        }
      })
      .catch(() => {})
  }, [])

  function loadCanvas(flow, snapshotOverride = null) {
    const canvas = toCanvas(flow.draft_graph)
    setNodes(canvas.nodes); setEdges(canvas.edges); setSelectedId(null)
    setSavedSnapshot(snapshotOverride !== null ? snapshotOverride : editorSnapshot(flow, flow.draft_graph))
  }

  async function open(flow) {
    setBusy(true); setError(''); setNotice('')
    try {
      const { data } = await api.get(`/api/dm-flows/${flow.id}`)
      const normalized = normalizeFlowMeta(data)
      setDraft(normalized)
      loadCanvas(normalized)
    } catch (requestError) { setError(requestError.response?.data?.detail || 'DM flow could not be opened.') }
    finally { setBusy(false) }
  }

  function startNew() {
    const graph = blankGraph()
    const fresh = normalizeFlowMeta({
      name: 'New campaign flow',
      description: '',
      draft_version: 1,
      draft_graph: graph,
      status: 'draft',
      trigger_type: 'campaign',
      trigger_config: { keywords: [], match_mode: 'contains', cooldown_minutes: 60 },
      priority: 100,
    })
    setDraft(fresh)
    loadCanvas({ draft_graph: graph }, editorSnapshot({ name: '', description: '', trigger_type: 'campaign', trigger_config: fresh.trigger_config, priority: 100 }, graph))
    setError(''); setNotice('')
  }

  function startFromTemplate(starter) {
    const graph = starter.buildGraph()
    const fresh = normalizeFlowMeta({
      name: starter.name,
      description: starter.description,
      draft_version: 1,
      draft_graph: graph,
      status: 'draft',
      trigger_type: starter.trigger_type,
      trigger_config: starter.trigger_config,
      priority: starter.priority,
    })
    setDraft(fresh)
    loadCanvas({ draft_graph: graph }, '')
    setError(''); setNotice(`Loaded "${starter.title}" starter. Customize the trigger & messages, then Publish.`)
  }

  function updateTrigger(partial) {
    setDraft((current) => {
      if (!current) return current
      const nextType = partial.trigger_type ?? current.trigger_type
      const nextConfig = partial.trigger_config
        ? normalizeTriggerConfig(nextType, { ...current.trigger_config, ...partial.trigger_config })
        : (partial.trigger_type && partial.trigger_type !== current.trigger_type
            ? normalizeTriggerConfig(nextType, {
                ...current.trigger_config,
                cooldown_minutes: nextType === 'first_inbound' ? 1440 : (current.trigger_config?.cooldown_minutes ?? 60),
              })
            : current.trigger_config)
      const nextPriority = partial.priority !== undefined ? partial.priority : current.priority
      return {
        ...current,
        trigger_type: nextType,
        trigger_config: nextConfig,
        priority: nextPriority,
      }
    })
  }

  function closeEditor() {
    if (hasUnsavedChanges && !window.confirm('Discard unsaved DM flow changes?')) return
    setSimOpen(false)
    setExecutionDetail(null)
    setDraft(null)
  }

  useEffect(() => {
    if (!hasUnsavedChanges) return undefined
    const warnBeforeUnload = (event) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', warnBeforeUnload)
    return () => window.removeEventListener('beforeunload', warnBeforeUnload)
  }, [hasUnsavedChanges])

  const onConnect = useCallback((connection) => {
    setEdges((current) => addEdge({ ...connection, id: `e_${crypto.randomUUID()}`, markerEnd: { type: MarkerType.ArrowClosed } }, current.filter((edge) => !(edge.source === connection.source && (edge.sourceHandle || 'default') === (connection.sourceHandle || 'default')))))
  }, [setEdges])

  function addNode(type) {
    const id = `n_${crypto.randomUUID().replaceAll('-', '').slice(0, 12)}`
    setNodes((current) => [...current, { id, type: 'flowStep', position: { x: 140 + (current.length % 3) * 230, y: 150 + current.length * 45 }, data: { stepType: type, config: defaultConfig(type) } }])
    setSelectedId(id)
  }

  function changeConfig(partial) {
    if (partial.choices && selected) {
      const validHandles = new Set(partial.choices.map((choice) => choice.key))
      validHandles.add('fallback')
      validHandles.add('timeout')
      setEdges((current) => current.filter((edge) => edge.source !== selectedId || validHandles.has(edge.sourceHandle || 'default')))
    }
    if (Object.hasOwn(partial, 'timeout_minutes') && !partial.timeout_minutes && selected) {
      setEdges((current) => current.filter((edge) => edge.source !== selectedId || edge.sourceHandle !== 'timeout'))
    }
    setNodes((current) => current.map((node) => node.id === selectedId ? { ...node, data: { ...node.data, config: { ...node.data.config, ...partial } } } : node))
  }

  function removeSelected() {
    if (!selected || selected.data.stepType === 'start') return
    setNodes((current) => current.filter((node) => node.id !== selected.id))
    setEdges((current) => current.filter((edge) => edge.source !== selected.id && edge.target !== selected.id))
    setSelectedId(null)
  }

  async function save() {
    if (draft.name.trim().length < 2) {
      setError('Enter a flow name with at least two characters.')
      setNotice('')
      return null
    }
    const normalizedMeta = normalizeFlowMeta(draft)
    if (normalizedMeta.trigger_type === 'keyword' && !normalizedMeta.trigger_config.keywords.length) {
      setError('Add at least one trigger keyword before saving a Keyword Match flow.')
      setNotice('')
      return null
    }
    setBusy(true); setError(''); setNotice('')
    const graph = fromCanvas(nodes, edges)
    try {
      await api.post('/api/dm-flows/validate', graph)
      const payload = {
        name: draft.name.trim(),
        description: draft.description.trim(),
        trigger_type: normalizedMeta.trigger_type,
        trigger_config: normalizedMeta.trigger_config,
        priority: normalizedMeta.priority,
        graph,
      }
      const response = draft.id
        ? await api.put(`/api/dm-flows/${draft.id}`, { ...payload, expected_version: draft.draft_version })
        : await api.post('/api/dm-flows', payload)
      const { data } = await api.get(`/api/dm-flows/${response.data.id}`)
      const savedFlow = normalizeFlowMeta({
        ...data,
        trigger_type: data.trigger_type ?? normalizedMeta.trigger_type,
        trigger_config: data.trigger_config ?? normalizedMeta.trigger_config,
        priority: data.priority ?? normalizedMeta.priority,
      })
      setDraft(savedFlow); loadCanvas(savedFlow); setNotice('Draft saved.'); await load()
      return savedFlow
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setError(Array.isArray(detail) ? detail.map((item) => item.msg).join(' ') : detail || 'DM flow could not be saved.')
      return null
    } finally { setBusy(false) }
  }

  async function publish() {
    const saved = await save()
    if (!saved) return
    setBusy(true); setError(''); setNotice('')
    try {
      await api.post(`/api/dm-flows/${saved.id}/publish`, { expected_version: saved.draft_version })
      const { data } = await api.get(`/api/dm-flows/${saved.id}`)
      const publishedFlow = normalizeFlowMeta({
        ...data,
        trigger_type: data.trigger_type ?? saved.trigger_type,
        trigger_config: data.trigger_config ?? saved.trigger_config,
        priority: data.priority ?? saved.priority,
      })
      setDraft(publishedFlow); loadCanvas(publishedFlow); setNotice(`Version ${publishedFlow.published_version?.version} published.`); await load()
    } catch (requestError) { setError(requestError.response?.data?.detail || 'DM flow could not be published.') }
    finally { setBusy(false) }
  }

  async function duplicate(flow) {
    setBusy(true); setError('')
    try { const { data } = await api.post(`/api/dm-flows/${flow.id}/duplicate`); await load(); await open(data) }
    catch (requestError) { setError(requestError.response?.data?.detail || 'DM flow could not be duplicated.') }
    finally { setBusy(false) }
  }

  async function archive() {
    if (!draft?.id) return
    setBusy(true); setError('')
    try { await api.post(`/api/dm-flows/${draft.id}/archive`, { expected_version: draft.draft_version }); setArchiveConfirm(false); setDraft(null); await load(); setNotice('DM flow archived.') }
    catch (requestError) {
      const message = requestError.response?.data?.detail || 'DM flow could not be archived.'
      setError(message)
      throw new Error(message)
    }
    finally { setBusy(false) }
  }

  async function runSimulation(nextReplies) {
    setSimBusy(true); setError('')
    try {
      const { data } = await api.post('/api/dm-flows/simulate', {
        graph: fromCanvas(nodes, edges),
        trigger_type: draft?.trigger_type || 'campaign',
        replies: nextReplies,
      })
      setSimReplies(nextReplies)
      setSimResult(data)
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setError(Array.isArray(detail) ? detail.map((item) => item.msg).join(' ') : detail || 'Flow simulation failed.')
    } finally {
      setSimBusy(false)
    }
  }

  function openSimulator() {
    setSimOpen(true)
    setSimInput('')
    runSimulation([])
  }

  async function inspectExecution(executionId) {
    setExecutionBusy(true); setError('')
    try {
      const { data } = await api.get(`/api/dm-flows/executions/${executionId}`)
      setExecutionDetail(data)
    } catch (requestError) {
      setError(requestError.response?.data?.detail || 'Could not load execution trace.')
    } finally {
      setExecutionBusy(false)
    }
  }

  async function executionAction(executionId, action) {
    setExecutionBusy(true); setError('')
    try {
      const { data } = await api.post(`/api/dm-flows/executions/${executionId}/${action}`)
      setExecutionDetail(data)
      if (draft?.id) {
        const refreshed = await api.get(`/api/dm-flows/${draft.id}`)
        setDraft(normalizeFlowMeta(refreshed.data))
      }
      setNotice(action === 'cancel' ? 'Execution cancelled.' : 'Execution queued to resume.')
    } catch (requestError) {
      setError(requestError.response?.data?.detail || `Could not ${action} execution.`)
    } finally {
      setExecutionBusy(false)
    }
  }

  if (draft) return <><div className="dm-flow-workspace">
    <header className="flow-toolbar">
      <button className="icon-button" aria-label="Close editor" onClick={closeEditor}><X /></button>
      <div className="flow-title-fields"><input aria-label="Flow name" required minLength="2" value={draft.name} maxLength="160" onChange={(event) => setDraft({ ...draft, name: event.target.value })} /><input aria-label="Flow description" value={draft.description || ''} maxLength="1000" placeholder="What this flow does" onChange={(event) => setDraft({ ...draft, description: event.target.value })} /></div>
      <div className="flow-toolbar-state">
        <button type="button" className="trigger-pill" onClick={() => setSelectedId(null)} title="Edit trigger settings">
          <Zap size={12} />{TRIGGER_LABELS[draft.trigger_type] || 'Campaign Reply'} · P{draft.priority ?? 100}
        </button>
        <Status value={draft.status} />
        {hasUnsavedChanges && <span className="flow-unsaved" role="status">Unsaved changes</span>}
      </div>
      <div className="flow-toolbar-actions">
        <button className="secondary-button" disabled={busy} onClick={openSimulator}><FlaskConical size={15} />Test flow</button>
        {draft.id && <button className="secondary-button" disabled={busy} onClick={() => setArchiveConfirm(true)}><Archive size={15} />Archive</button>}
        <button className="secondary-button" disabled={busy} onClick={save}><Save size={15} />Save draft</button>
        <button className="primary-button" disabled={busy} onClick={publish}><CheckCircle2 size={15} />Publish</button>
      </div>
    </header>
    {error && <div className="alert error flow-alert" role="alert">{error}</div>}{notice && <div className="alert success flow-alert" role="status">{notice}</div>}
    <div className="flow-builder">
      <aside className="flow-palette"><span className="eyebrow">FLOW COMPONENTS</span><p>Add a step, then connect its branch handle to the next step.</p>{nodeCatalog.map(([type, label, Icon]) => <button key={type} onClick={() => addNode(type)}><Icon size={16} /><span>{label}</span><Plus size={13} /></button>)}</aside>
      <main className="flow-canvas"><ReactFlow nodes={nodes} edges={edges} nodeTypes={nodeTypes} onNodesChange={onNodesChange} onEdgesChange={onEdgesChange} onConnect={onConnect} onNodeClick={(_, node) => setSelectedId(node.id)} onPaneClick={() => setSelectedId(null)} fitView fitViewOptions={{ padding: 0.28 }}><Background gap={18} size={1} /><MiniMap position="bottom-left" pannable zoomable /><Controls position="top-left" /></ReactFlow></main>
      <aside className="flow-inspector">
        {selected ? (
          <>
            <NodeInspector node={selected} templates={approvedTemplates} change={changeConfig} remove={removeSelected} />
            {selected.data.stepType === 'start' && (
              <TriggerConfigPanel draft={draft} onChange={updateTrigger} />
            )}
          </>
        ) : (
          <>
            <TriggerConfigPanel draft={draft} onChange={updateTrigger} />
            <div className="empty compact"><MousePointerClick size={22} /><p>Select a step on the canvas to edit its message, choices, template fallback, or timeout.</p></div>
            {draft.id && <ExecutionSummary executions={executions} onInspect={inspectExecution} />}
          </>
        )}
      </aside>
    </div>
  </div>
  {simOpen && (
    <Drawer open onOpenChange={(open) => { if (!open) setSimOpen(false) }} kicker="DRY-RUN SIMULATOR" title="Test DM flow" description="Simulate customer replies and timeouts without sending real WhatsApp messages.">
      <div className="sim-panel">
        <div className="sim-header">
          {simResult && <Status value={simResult.status} />}
          <button type="button" className="secondary-button compact" onClick={() => runSimulation([])} disabled={simBusy}><RotateCcw size={14} />Reset</button>
          <button type="button" className="secondary-button compact" onClick={() => runSimulation([...simReplies, '__timeout__'])} disabled={simBusy}><Clock3 size={14} />Trigger timeout</button>
        </div>
        <div className="sim-steps">
          {(simResult?.steps || []).map((step, idx) => (
            <div key={idx} className={`sim-step type-${step.type}`}>
              <strong>{step.node_id} · {step.type.replaceAll('_', ' ')}</strong>
              {step.message && <p>{step.message}</p>}
              {step.buttons?.length > 0 && <small>Buttons: {step.buttons.join(' · ')}</small>}
              {step.text && <p>Customer: “{step.text}”{step.branch ? ` → ${step.branch}` : ''}</p>}
              {step.summary && <small>{step.summary}</small>}
              {step.field && <small>Contact {step.field} = {step.value}</small>}
              {step.template_id && <small>Template #{step.template_id} ({(step.parameters || []).join(', ')})</small>}
            </div>
          ))}
        </div>
        <form className="sim-reply-form" onSubmit={(event) => {
          event.preventDefault()
          if (!simInput.trim()) return
          const next = [...simReplies, simInput.trim()]
          setSimInput('')
          runSimulation(next)
        }}>
          <input aria-label="Simulated customer reply" value={simInput} onChange={(e) => setSimInput(e.target.value)} placeholder="Type a customer reply (e.g. Yes, human, or info)…" />
          <button className="primary-button compact" disabled={simBusy}><Send size={14} />Send reply</button>
        </form>
        {simResult?.variables && (
          <div className="sim-vars">
            <strong>Captured variables</strong>
            <pre>{JSON.stringify(simResult.variables, null, 2)}</pre>
          </div>
        )}
      </div>
    </Drawer>
  )}
  {executionDetail && (
    <Drawer open onOpenChange={(open) => { if (!open) setExecutionDetail(null) }} kicker={`EXECUTION #${executionDetail.id}`} title={executionDetail.phone} description={`${executionDetail.flow_name} · v${executionDetail.flow_version} · Node: ${executionDetail.current_node_id}`}>
      <div className="sim-panel">
        <div className="sim-header">
          <Status value={executionDetail.status} />
          {['failed', 'expired'].includes(executionDetail.status) && (
            <button type="button" className="primary-button compact" disabled={executionBusy} onClick={() => executionAction(executionDetail.id, 'resume')}><RotateCcw size={14} />Resume</button>
          )}
          {!['completed', 'cancelled', 'handed_off'].includes(executionDetail.status) && (
            <button type="button" className="danger-button compact" disabled={executionBusy} onClick={() => executionAction(executionDetail.id, 'cancel')}><XCircle size={14} />Cancel</button>
          )}
        </div>
        {executionDetail.error && <div className="alert error">{executionDetail.error}</div>}
        <div className="sim-steps">
          {(executionDetail.events || []).map((ev) => (
            <div key={ev.id} className="sim-step">
              <strong>{ev.event_type.replaceAll('_', ' ')}</strong>
              <small>{ev.node_id || '—'} · {new Date(ev.created_at).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' })}</small>
              {ev.details && Object.keys(ev.details).length > 0 && <small>{JSON.stringify(ev.details)}</small>}
            </div>
          ))}
        </div>
        {executionDetail.variables && (
          <div className="sim-vars">
            <strong>Variables</strong>
            <pre>{JSON.stringify(executionDetail.variables, null, 2)}</pre>
          </div>
        )}
      </div>
    </Drawer>
  )}
  <ConfirmDialog open={archiveConfirm} title="Archive this DM flow?" description="It will no longer appear when creating a campaign. Existing campaigns keep their pinned, immutable flow version." confirmLabel="Archive flow" busy={busy} onOpenChange={(open) => { if (!busy) setArchiveConfirm(open) }} onConfirm={archive} /></>

  return <>
    <PageTitle kicker="WHATSAPP AUTOMATION" title="DM Flows" subtitle="Build keyword, first-inbound, manual Inbox, and campaign reply journeys with priority routing." action={<button className="primary-button" onClick={startNew}><Plus size={16} />New DM Flow</button>} />
    {error && <div className="alert error" role="alert">{error}</div>}{notice && <div className="alert success" role="status">{notice}</div>}

    <section className="starter-strip">
      <div className="starter-strip-head">
        <span className="eyebrow"><Sparkles size={12} /> QUICK-START TEMPLATES</span>
        <small className="muted">Launch a ready-made Mechman DM flow in one click.</small>
      </div>
      <div className="starter-grid">
        {STARTER_TEMPLATES.map((starter) => (
          <button key={starter.key} type="button" className="starter-card" onClick={() => startFromTemplate(starter)}>
            <span className="trigger-pill static"><Zap size={11} />{TRIGGER_LABELS[starter.trigger_type]}</span>
            <strong>{starter.title}</strong>
            <small>{starter.summary}</small>
          </button>
        ))}
      </div>
    </section>

    {loading ? <section className="panel empty"><Loader2 className="spin" />Loading DM flows…</section> : flows.length ? <section className="flow-list">{flows.map((flow) => <article key={flow.id} className="flow-card"><div className="flow-card-icon"><Bot /></div><div><div className="flow-card-meta"><span className="eyebrow">{flow.published_version ? `VERSION ${flow.published_version.version}` : 'DRAFT'}</span><span className="trigger-pill static"><Zap size={11} />{triggerBadgeText(flow)}</span><span className="priority-chip">Priority {flow.priority ?? 100}</span></div><h2>{flow.name}</h2><p>{flow.description || 'WhatsApp automated reply flow.'}</p><small>Updated {new Date(flow.updated_at).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' })}</small></div><Status value={flow.status} /><div className="flow-card-actions"><button className="secondary-button compact" onClick={() => duplicate(flow)}><Copy size={14} />Duplicate</button><button className="primary-button compact" onClick={() => open(flow)}>Open flow</button></div></article>)}</section> : <section className="panel empty"><Bot size={32} /><h2>No DM flows yet</h2><p>Create a flow or pick a quick-start template above, connect each branch, then publish it.</p><button className="primary-button" onClick={startNew}><Plus size={16} />Create first flow</button></section>}
  </>
}

function TriggerConfigPanel({ draft, onChange }) {
  const triggerType = draft.trigger_type || 'campaign'
  const triggerConfig = normalizeTriggerConfig(triggerType, draft.trigger_config)
  const [keywordsText, setKeywordsText] = useState(() => triggerConfig.keywords.join(', '))
  const keywordsInputRef = useRef(null)

  useEffect(() => {
    if (document.activeElement !== keywordsInputRef.current) {
      setKeywordsText(triggerConfig.keywords.join(', '))
    }
  }, [draft.id, triggerType, triggerConfig.keywords.join(',')])

  function handleKeywordsChange(value) {
    setKeywordsText(value)
    const parsed = value.split(',').map((item) => item.trim()).filter(Boolean)
    onChange({ trigger_config: { keywords: parsed } })
  }

  return (
    <section className="trigger-config-card" aria-label="Trigger configuration">
      <div className="trigger-config-head">
        <span className="eyebrow">FLOW TRIGGER</span>
        <h3>When this flow starts</h3>
      </div>
      <label>
        Trigger type
        <select
          aria-label="Trigger type"
          value={triggerType}
          onChange={(event) => onChange({ trigger_type: event.target.value })}
        >
          {TRIGGER_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>{option.label}</option>
          ))}
        </select>
      </label>

      {triggerType === 'keyword' && (
        <>
          <label>
            Trigger keywords
            <input
              ref={keywordsInputRef}
              aria-label="Trigger keywords"
              value={keywordsText}
              onChange={(event) => handleKeywordsChange(event.target.value)}
              placeholder="price, brochure, quote, demo"
            />
            <small>Comma-separated keywords matched case-insensitively on inbound messages.</small>
          </label>
          <label>
            Match mode
            <select
              aria-label="Match mode"
              value={triggerConfig.match_mode}
              onChange={(event) => onChange({ trigger_config: { match_mode: event.target.value } })}
            >
              <option value="contains">Contains</option>
              <option value="exact">Exact match</option>
              <option value="starts_with">Starts with</option>
            </select>
          </label>
          <label>
            Cooldown (minutes)
            <input
              aria-label="Cooldown (minutes)"
              type="number"
              min="0"
              max="10080"
              value={triggerConfig.cooldown_minutes}
              onChange={(event) => onChange({ trigger_config: { cooldown_minutes: Math.max(0, Math.min(10080, Number(event.target.value) || 0)) } })}
            />
            <small>Minimum wait before this keyword flow re-triggers for the same contact.</small>
          </label>
        </>
      )}

      {triggerType === 'first_inbound' && (
        <label>
          Cooldown (minutes)
          <input
            aria-label="Cooldown (minutes)"
            type="number"
            min="0"
            max="43200"
            value={triggerConfig.cooldown_minutes}
            onChange={(event) => onChange({ trigger_config: { cooldown_minutes: Math.max(0, Number(event.target.value) || 0) } })}
          />
          <small>Prevents re-triggering for the same lead within this cooldown window.</small>
        </label>
      )}

      <label>
        Priority (1–1000)
        <input
          aria-label="Flow priority"
          type="number"
          min="1"
          max="1000"
          value={draft.priority ?? 100}
          onChange={(event) => {
            const val = Number(event.target.value)
            onChange({ priority: Number.isFinite(val) ? Math.min(1000, Math.max(1, val)) : 100 })
          }}
        />
        <small>Lower numbers run first when multiple flows match an inbound message.</small>
      </label>
    </section>
  )
}

function NodeInspector({ node, templates = [], change, remove }) {
  const type = node.data.stepType
  const config = node.data.config || {}
  const choices = config.choices || []
  function updateChoice(index, partial) { change({ choices: choices.map((choice, current) => current === index ? { ...choice, ...partial } : choice) }) }
  function addChoice() {
    const used = new Set(choices.map((c) => c.key))
    let number = choices.length + 1
    while (used.has(`choice_${number}`)) number += 1
    change({ choices: [...choices, { key: `choice_${number}`, label: `Choice ${number}`, aliases: [] }] })
  }
  const selectedTemplate = templates.find((item) => item.id === Number(config.template_id))
  const selectedFallback = templates.find((item) => item.id === Number(config.fallback_template_id))
  const textTemplates = templates.filter((item) => !['IMAGE', 'VIDEO', 'DOCUMENT'].includes(String(item.header_format || '').toUpperCase()))

  return <><div className="inspector-head"><div><span className="eyebrow">STEP SETTINGS</span><h3>{labels[type]}</h3></div>{type !== 'start' && <button className="icon-button danger" aria-label="Delete step" onClick={remove}><Trash2 /></button>}</div>
    {['send_text', 'send_buttons'].includes(type) && (
      <>
        <label>Message<textarea rows="5" maxLength={type === 'send_buttons' ? 1024 : 4096} value={config.text || ''} onChange={(event) => change({ text: event.target.value })} /></label>
        <label>
          24h window fallback template <span className="optional-label">Optional</span>
          <select
            aria-label="Fallback template"
            value={config.fallback_template_id || ''}
            onChange={(event) => {
              const id = event.target.value ? Number(event.target.value) : undefined
              const tpl = textTemplates.find((item) => item.id === id)
              const count = templateVarCount(tpl)
              change({
                fallback_template_id: id,
                fallback_parameters: id ? Array(count).fill('{{name}}') : [],
              })
            }}
          >
            <option value="">None — only send within 24h window</option>
            {textTemplates.map((item) => <option key={item.id} value={item.id}>{item.name} ({item.language})</option>)}
          </select>
          <small>Used automatically if the 24-hour customer service window closed (prevents Meta error #131047).</small>
        </label>
        {selectedFallback && Array.from({ length: templateVarCount(selectedFallback) }, (_, idx) => (
          <label key={idx}>
            Fallback {`{{${idx + 1}}}`}
            <input
              value={(config.fallback_parameters || [])[idx] || ''}
              onChange={(event) => {
                const next = Array.from({ length: templateVarCount(selectedFallback) }, (_, p) => p === idx ? event.target.value : (config.fallback_parameters || [])[p] || '')
                change({ fallback_parameters: next })
              }}
              placeholder="{{name}}"
            />
          </label>
        ))}
      </>
    )}
    {type === 'send_template' && (
      <>
        <label>
          Approved Meta template
          <select
            aria-label="Approved Meta template"
            value={config.template_id || ''}
            onChange={(event) => {
              const id = event.target.value ? Number(event.target.value) : ''
              const tpl = textTemplates.find((item) => item.id === id)
              const count = templateVarCount(tpl)
              change({ template_id: id, parameters: Array(count).fill('{{name}}') })
            }}
          >
            <option value="">Choose an approved template</option>
            {textTemplates.map((item) => <option key={item.id} value={item.id}>{item.name} ({item.category})</option>)}
          </select>
          <small>Safe to send after multi-day delays when the 24-hour service window has closed.</small>
        </label>
        {selectedTemplate && <p className="muted">{selectedTemplate.body}</p>}
        {selectedTemplate && Array.from({ length: templateVarCount(selectedTemplate) }, (_, idx) => (
          <label key={idx}>
            Parameter {`{{${idx + 1}}}`}
            <input
              value={(config.parameters || [])[idx] || ''}
              onChange={(event) => {
                const next = Array.from({ length: templateVarCount(selectedTemplate) }, (_, p) => p === idx ? event.target.value : (config.parameters || [])[p] || '')
                change({ parameters: next })
              }}
              placeholder="{{name}} or {{last_reply}}"
            />
          </label>
        ))}
      </>
    )}
    {['reply_router', 'send_buttons'].includes(type) && <div className="choice-editor"><div className="choice-editor-title"><strong>Customer replies</strong><small>Each choice creates a branch on the canvas.</small></div>{choices.map((choice, index) => <ChoiceEditor key={`${node.id}:${choice.key}`} choice={choice} index={index} isButton={type === 'send_buttons'} update={(partial) => updateChoice(index, partial)} remove={choices.length > 1 ? () => change({ choices: choices.filter((_, current) => current !== index) }) : null} />)}{choices.length < 3 && <button className="secondary-button compact" onClick={addChoice}><Plus size={13} />Add choice</button>}<small>Connect each choice branch. “Other” catches replies that do not match any choice.</small></div>}
    {['reply_router', 'send_buttons', 'wait_reply'].includes(type) && (
      <label>
        Save reply to variable <span className="optional-label">Optional</span>
        <input
          aria-label="Save reply to variable"
          value={config.save_as || ''}
          maxLength="40"
          placeholder="e.g. machine_type or city"
          onChange={(event) => change({ save_as: event.target.value.trim() || undefined })}
        />
        <small>Reuse later in messages or conditions as {`{{${config.save_as || 'variable_name'}}}`}.</small>
      </label>
    )}
    {['reply_router', 'send_buttons'].includes(type) && (
      <label>
        Unmatched reply prompt <span className="optional-label">Optional</span>
        <input
          aria-label="Unmatched reply prompt"
          maxLength="1024"
          value={config.retry_prompt || ''}
          placeholder="Please reply with one of the options above, or type 'human' for help."
          onChange={(event) => change({ retry_prompt: event.target.value || undefined })}
        />
        <small>Sent up to 2 times if the customer replies with an unrecognized message.</small>
      </label>
    )}
    {['reply_router', 'send_buttons', 'wait_reply'].includes(type) && <div className="timeout-editor"><label className="timeout-toggle"><input type="checkbox" checked={Boolean(config.timeout_minutes)} onChange={(event) => change({ timeout_minutes: event.target.checked ? 60 : undefined })} /><span><strong>Add a no-reply path</strong><small>Continue automatically if the customer does not reply.</small></span></label>{config.timeout_minutes && <label>Wait before continuing<div className="input-with-unit"><input aria-label="No-reply wait time" type="number" min="1" max="10080" value={config.timeout_minutes} onChange={(event) => change({ timeout_minutes: event.target.value ? Number(event.target.value) : 1 })} /><span>minutes</span></div><small>Connect the Timeout branch to define what happens next.</small></label>}</div>}
    {type === 'condition' && <><label>Variable<input value={config.field || ''} onChange={(event) => change({ field: event.target.value })} placeholder="last_reply_choice" /></label><label>Operator<select value={config.operator || 'equals'} onChange={(event) => change({ operator: event.target.value })}><option value="equals">Equals</option><option value="not_equals">Does not equal</option><option value="contains">Contains</option><option value="exists">Exists</option></select></label>{config.operator !== 'exists' && <label>Value<input value={config.value || ''} onChange={(event) => change({ value: event.target.value })} /></label>}</>}
    {type === 'delay' && <label>Delay in minutes<input type="number" min="1" max="10080" value={config.minutes || 1} onChange={(event) => change({ minutes: Number(event.target.value) })} /></label>}
    {type === 'update_contact' && (
      <>
        <label>
          Contact field
          <select value={config.field || 'lead_stage'} onChange={(event) => change({ field: event.target.value, value: event.target.value === 'lead_stage' ? 'qualified' : config.value || '' })}>
            {['name', 'email', 'company', 'designation', 'city', 'lead_stage', 'notes'].map((field) => <option key={field}>{field}</option>)}
          </select>
        </label>
        {config.field === 'lead_stage' ? (
          <label>
            Stage value
            <select value={config.value || 'qualified'} onChange={(event) => change({ value: event.target.value })}>
              {['new', 'qualified', 'proposal', 'won', 'lost'].map((stage) => <option key={stage} value={stage}>{stage}</option>)}
            </select>
          </label>
        ) : (
          <label>Value<input value={config.value || ''} onChange={(event) => change({ value: event.target.value })} placeholder="Use {{last_reply}} for captured text" /></label>
        )}
        {config.field === 'notes' && (
          <label className="timeout-toggle">
            <input type="checkbox" checked={config.append !== false} onChange={(event) => change({ append: event.target.checked })} />
            <span><strong>Append to existing notes</strong><small>Keep prior sales notes instead of overwriting them.</small></span>
          </label>
        )}
      </>
    )}
    {type === 'handoff' && <label>Handoff reason<input value={config.reason || ''} onChange={(event) => change({ reason: event.target.value })} /></label>}
    {type === 'start' && <p className="muted">This entry step runs when the flow trigger fires. It cannot be removed.</p>}
    {type === 'end' && <p className="muted">The execution completes when it reaches this step.</p>}
  </>
}

function ChoiceEditor({ choice, index, isButton, update, remove }) {
  const additionalAliases = () => {
    const labelMatch = String(choice.label || '').trim().toLocaleLowerCase()
    return (choice.aliases || []).filter((alias) => String(alias).trim().toLocaleLowerCase() !== labelMatch)
  }
  const [aliasText, setAliasText] = useState(() => additionalAliases().join(', '))
  const aliasInput = useRef(null)

  useEffect(() => {
    if (document.activeElement !== aliasInput.current) setAliasText(additionalAliases().join(', '))
  }, [choice.key, choice.label])

  function updateAliases(value) {
    setAliasText(value)
    update({ aliases: value.split(',').map((alias) => alias.trim()).filter(Boolean) })
  }

  return <section className="choice-card" aria-label={`Choice ${index + 1}`}>
    <div className="choice-card-head"><strong>Choice {index + 1}</strong>{remove && <button className="icon-button" aria-label={`Remove ${choice.label} choice`} onClick={remove}><X size={16} /></button>}</div>
    <label>{isButton ? 'Button text' : 'Choice name'}<input aria-label={`Choice ${index + 1} name`} maxLength="20" value={choice.label} onChange={(event) => update({ label: event.target.value })} /><small>This exact reply is always accepted.</small></label>
    <label>Also accept <span className="optional-label">Optional</span><input ref={aliasInput} aria-label={`Choice ${index + 1} additional replies`} value={aliasText} onChange={(event) => updateAliases(event.target.value)} placeholder="y, yep, sure" /><small>Add other accepted replies, separated by commas.</small></label>
  </section>
}

function ExecutionSummary({ executions, onInspect }) {
  const totals = useMemo(() => executions.reduce((result, execution) => ({ ...result, [execution.status]: (result[execution.status] || 0) + 1 }), {}), [executions])
  return <div className="execution-summary"><strong>Recent executions</strong>{executions.length ? <><div className="execution-totals">{Object.entries(totals).map(([status, count]) => <span key={status}><Status value={status} />{count}</span>)}</div><div className="execution-recent">{executions.slice(0, 8).map((execution) => <button key={execution.id} type="button" className="execution-row-btn" onClick={() => onInspect?.(execution.id)}><span>{execution.phone}</span><small>{execution.current_node_id}</small><Status value={execution.status} /></button>)}</div></> : <small>No conversation has run this flow yet.</small>}</div>
}
