import {
  ArrowUpRight,
  Bot,
  Briefcase,
  CalendarDays,
  ContactRound,
  FileText,
  Kanban,
  LayoutDashboard,
  Megaphone,
  MessagesSquare,
  Plus,
  Search,
  Settings,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import api from '../api'

const QUICK_ACTIONS = [
  { id: 'act-new-deal', group: 'Create', label: 'Create new deal', hint: 'Open pipeline composer', to: '/pipeline?new=1', icon: Plus },
  { id: 'act-new-contact', group: 'Create', label: 'Create new contact', hint: 'Add to CRM directory', to: '/crm?new=1', icon: Plus },
  { id: 'act-new-meeting', group: 'Create', label: 'Schedule meeting', hint: 'Book a technical demo', to: '/meetings?new=1', icon: Plus },
  { id: 'nav-overview', group: 'Navigate', label: 'Go to Overview', hint: 'Sales day & KPIs', to: '/', icon: LayoutDashboard },
  { id: 'nav-pipeline', group: 'Navigate', label: 'Go to Pipeline', hint: 'Deals kanban board', to: '/pipeline', icon: Kanban },
  { id: 'nav-inbox', group: 'Navigate', label: 'Go to Inbox', hint: 'WhatsApp conversations', to: '/conversations', icon: MessagesSquare },
  { id: 'nav-meetings', group: 'Navigate', label: 'Go to Meetings', hint: 'Scheduled demos', to: '/meetings', icon: CalendarDays },
  { id: 'nav-contacts', group: 'Navigate', label: 'Go to Contacts', hint: 'CRM directory', to: '/crm', icon: ContactRound },
  { id: 'nav-campaigns', group: 'Navigate', label: 'Go to Campaigns', hint: 'WhatsApp broadcasts', to: '/campaigns', icon: Megaphone },
  { id: 'nav-templates', group: 'Navigate', label: 'Go to Templates', hint: 'Meta message templates', to: '/templates', icon: FileText },
  { id: 'nav-flows', group: 'Navigate', label: 'Go to DM Flows', hint: 'Automated reply flows', to: '/dm-flows', icon: Bot },
  { id: 'nav-settings', group: 'Navigate', label: 'Go to Settings', hint: 'WhatsApp, billing & account', to: '/settings', icon: Settings },
]

function formatInr(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return ''
  return `₹${Number(value).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`
}

function humanize(value = '') {
  return String(value).replaceAll('_', ' ').replace(/\b\w/g, (c) => c.toUpperCase())
}

export default function CommandPalette({ open, onClose }) {
  const navigate = useNavigate()
  const inputRef = useRef(null)
  const reqIdRef = useRef(0)
  const [query, setQuery] = useState('')
  const [loading, setLoading] = useState(false)
  const [searchError, setSearchError] = useState(false)
  const [results, setResults] = useState({ contacts: [], deals: [], meetings: [] })
  const [activeIndex, setActiveIndex] = useState(0)

  useEffect(() => {
    if (!open) {
      setQuery('')
      setResults({ contacts: [], deals: [], meetings: [] })
      setSearchError(false)
      setActiveIndex(0)
      return undefined
    }
    const timer = window.setTimeout(() => inputRef.current?.focus(), 10)
    return () => window.clearTimeout(timer)
  }, [open])

  useEffect(() => {
    if (!open) return undefined
    const trimmed = query.trim()
    if (!trimmed) {
      setResults({ contacts: [], deals: [], meetings: [] })
      setLoading(false)
      setSearchError(false)
      return undefined
    }

    const currentReq = ++reqIdRef.current
    setLoading(true)
    setSearchError(false)

    const timer = window.setTimeout(() => {
      api.get('/api/search', { params: { q: trimmed } })
        .then(({ data }) => {
          if (reqIdRef.current !== currentReq) return
          const payload = data && typeof data === 'object' ? data : {}
          setResults({
            contacts: Array.isArray(payload.contacts) ? payload.contacts : [],
            deals: Array.isArray(payload.deals) ? payload.deals : [],
            meetings: Array.isArray(payload.meetings) ? payload.meetings : [],
          })
          setActiveIndex(0)
        })
        .catch(() => {
          if (reqIdRef.current !== currentReq) return
          setResults({ contacts: [], deals: [], meetings: [] })
          setSearchError(true)
        })
        .finally(() => {
          if (reqIdRef.current === currentReq) setLoading(false)
        })
    }, 180)

    return () => window.clearTimeout(timer)
  }, [open, query])

  const sections = useMemo(() => {
    const trimmed = query.trim().toLowerCase()
    const list = []

    if (trimmed) {
      if (results.contacts.length) {
        list.push({
          title: 'Contacts',
          items: results.contacts.map((contact) => ({
            id: `contact-${contact.id}`,
            label: contact.name || contact.phone || 'Unnamed contact',
            sub: [contact.company, contact.phone, contact.email].filter(Boolean).join(' · '),
            meta: contact.lead_stage ? humanize(contact.lead_stage) : '',
            to: `/crm?contact=${contact.id}`,
            icon: ContactRound,
          })),
        })
      }
      if (results.deals.length) {
        list.push({
          title: 'Deals',
          items: results.deals.map((deal) => ({
            id: `deal-${deal.id}`,
            label: deal.title || deal.name || `Deal #${deal.id}`,
            sub: [deal.company || deal.contact_name, deal.stage ? humanize(deal.stage) : ''].filter(Boolean).join(' · '),
            meta: formatInr(deal.value_inr ?? deal.amount_inr ?? deal.value),
            to: `/pipeline?deal=${deal.id}`,
            icon: Briefcase,
          })),
        })
      }
      if (results.meetings.length) {
        list.push({
          title: 'Meetings',
          items: results.meetings.map((meeting) => ({
            id: `meeting-${meeting.id}`,
            label: meeting.name || `Meeting #${meeting.id}`,
            sub: [meeting.interest || meeting.company, meeting.status ? humanize(meeting.status) : ''].filter(Boolean).join(' · '),
            meta: meeting.start_at
              ? new Date(meeting.start_at).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', timeZone: 'Asia/Kolkata' })
              : '',
            to: `/meetings?meeting=${meeting.id}`,
            icon: CalendarDays,
          })),
        })
      }
    }

    const matchedActions = QUICK_ACTIONS.filter((action) => {
      if (!trimmed) return true
      return `${action.label} ${action.hint} ${action.group}`.toLowerCase().includes(trimmed)
    })

    const createActions = matchedActions.filter((item) => item.group === 'Create')
    const navActions = matchedActions.filter((item) => item.group === 'Navigate')

    if (createActions.length) {
      list.push({
        title: 'Quick actions',
        items: createActions.map((item) => ({
          id: item.id,
          label: item.label,
          sub: item.hint,
          meta: '',
          to: item.to,
          icon: item.icon,
        })),
      })
    }
    if (navActions.length) {
      list.push({
        title: 'Navigation',
        items: navActions.map((item) => ({
          id: item.id,
          label: item.label,
          sub: item.hint,
          meta: '',
          to: item.to,
          icon: item.icon,
        })),
      })
    }

    return list
  }, [query, results])

  const flatItems = useMemo(() => sections.flatMap((section) => section.items), [sections])

  useEffect(() => {
    if (activeIndex >= flatItems.length) {
      setActiveIndex(0)
    }
  }, [flatItems.length, activeIndex])

  function selectItem(item) {
    if (!item) return
    onClose?.()
    navigate(item.to)
  }

  function handleKeyDown(event) {
    if (event.key === 'Escape') {
      event.preventDefault()
      onClose?.()
      return
    }
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      if (!flatItems.length) return
      setActiveIndex((idx) => (idx + 1) % flatItems.length)
      return
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault()
      if (!flatItems.length) return
      setActiveIndex((idx) => (idx - 1 + flatItems.length) % flatItems.length)
      return
    }
    if (event.key === 'Enter' && flatItems[activeIndex]) {
      event.preventDefault()
      selectItem(flatItems[activeIndex])
    }
  }

  if (!open) return null

  let runningIndex = -1

  return (
    <div
      className="cmd-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose?.()
      }}
    >
      <div
        className="cmd-dialog"
        role="dialog"
        aria-modal="true"
        aria-label="Command palette"
        onKeyDown={handleKeyDown}
      >
        <div className="cmd-input-wrap">
          <Search size={16} aria-hidden="true" />
          <input
            ref={inputRef}
            className="cmd-input"
            type="text"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Search contacts, deals, meetings, or jump to a page..."
            aria-label="Search workspace"
          />
          {loading && <span className="badge badge-neutral">Searching</span>}
          <span className="kbd">Esc</span>
        </div>

        <div className="cmd-list" role="listbox" aria-label="Search results and actions">
          {flatItems.length === 0 ? (
            <div className="cmd-empty">
              {loading
                ? 'Searching Mechman CRM...'
                : searchError
                  ? 'Live search is temporarily unavailable. Try a quick navigation keyword.'
                  : `No matches found for "${query.trim()}".`}
            </div>
          ) : (
            sections.map((section) => (
              <div className="cmd-group" key={section.title}>
                <div className="cmd-group-label">{section.title}</div>
                {section.items.map((item) => {
                  runningIndex += 1
                  const itemIndex = runningIndex
                  const isSelected = itemIndex === activeIndex
                  const Icon = item.icon
                  return (
                    <button
                      key={item.id}
                      type="button"
                      role="option"
                      aria-selected={isSelected}
                      className={`cmd-item ${isSelected ? 'active' : ''}`}
                      onMouseEnter={() => setActiveIndex(itemIndex)}
                      onClick={() => selectItem(item)}
                    >
                      <span className="cmd-item-main">
                        <Icon size={15} aria-hidden="true" />
                        <span className="cmd-item-text">
                          <strong>{item.label}</strong>
                          {item.sub && <small>{item.sub}</small>}
                        </span>
                      </span>
                      <span className="cmd-item-meta">
                        {item.meta && <span>{item.meta}</span>}
                        <ArrowUpRight size={13} aria-hidden="true" />
                      </span>
                    </button>
                  )
                })}
              </div>
            ))
          )}
        </div>

        <div className="cmd-footer">
          <div className="cmd-footer-hints">
            <span><span className="kbd">↑</span><span className="kbd">↓</span> Navigate</span>
            <span><span className="kbd">↵</span> Open</span>
            <span><span className="kbd">Esc</span> Close</span>
          </div>
          <span>Mechman Command</span>
        </div>
      </div>
    </div>
  )
}
