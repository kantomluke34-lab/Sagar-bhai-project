import {
  Bot,
  Briefcase,
  CalendarDays,
  ChevronDown,
  ChevronRight,
  ContactRound,
  FileText,
  Kanban,
  LayoutDashboard,
  LogOut,
  Megaphone,
  MessagesSquare,
  Plus,
  Search,
  Settings,
  UserPlus,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { NavLink, useLocation, useNavigate } from 'react-router-dom'
import { useAuth } from '../contexts/AuthContext'

const salesLinks = [
  ['/', 'Overview', LayoutDashboard],
  ['/pipeline', 'Pipeline', Kanban],
  ['/conversations', 'Inbox', MessagesSquare],
  ['/meetings', 'Meetings', CalendarDays],
  ['/crm', 'Contacts', ContactRound],
]

const outreachLinks = [
  ['/campaigns', 'Campaigns', Megaphone],
  ['/templates', 'Templates', FileText],
  ['/dm-flows', 'DM Flows', Bot],
]

const quickCreateItems = [
  { label: 'New Deal', to: '/pipeline?new=1', icon: Briefcase },
  { label: 'New Contact', to: '/crm?new=1', icon: UserPlus },
  { label: 'Schedule Meeting', to: '/meetings?new=1', icon: CalendarDays },
  { label: 'Open Inbox', to: '/conversations', icon: MessagesSquare },
]

function initials(name = '') {
  const parts = String(name).trim().split(/\s+/).filter(Boolean)
  if (!parts.length) return 'MS'
  return parts.slice(0, 2).map((part) => part[0]?.toUpperCase() || '').join('')
}

function isEditableTarget(target) {
  if (!target) return false
  const tag = target.tagName?.toLowerCase()
  return tag === 'input' || tag === 'textarea' || tag === 'select' || target.isContentEditable
}

export default function Sidebar({ onNavigate, onOpenSearch }) {
  const { user, logout } = useAuth()
  const navigate = useNavigate()
  const location = useLocation()
  const [createOpen, setCreateOpen] = useState(false)
  const [outreachOpen, setOutreachOpen] = useState(true)
  const actionsRef = useRef(null)

  useEffect(() => {
    if (outreachLinks.some(([to]) => location.pathname.startsWith(to))) {
      setOutreachOpen(true)
    }
  }, [location.pathname])

  useEffect(() => {
    const handlePointerDown = (event) => {
      if (actionsRef.current && !actionsRef.current.contains(event.target)) {
        setCreateOpen(false)
      }
    }
    const handleKeyDown = (event) => {
      if (event.key === 'Escape' && createOpen) {
        setCreateOpen(false)
        return
      }
      if (
        event.key.toLowerCase() === 'c'
        && !event.metaKey
        && !event.ctrlKey
        && !event.altKey
        && !isEditableTarget(event.target)
      ) {
        event.preventDefault()
        setCreateOpen((open) => !open)
      }
    }
    document.addEventListener('mousedown', handlePointerDown)
    window.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('mousedown', handlePointerDown)
      window.removeEventListener('keydown', handleKeyDown)
    }
  }, [createOpen])

  function handleQuickCreate(to) {
    setCreateOpen(false)
    navigate(to)
    onNavigate?.()
  }

  return (
    <div className="sidebar">
      <div className="brand">
        <div className="brand-mark">MS</div>
        <div>
          <strong>Mechman</strong>
          <span>Sales CRM</span>
        </div>
      </div>

      <div className="sidebar-actions" ref={actionsRef}>
        <button
          type="button"
          className="sidebar-create-btn"
          aria-expanded={createOpen}
          aria-haspopup="menu"
          onClick={() => setCreateOpen((open) => !open)}
        >
          <Plus size={15} aria-hidden="true" />
          <span>Quick Create</span>
          <span className="kbd">C</span>
        </button>

        {createOpen && (
          <div className="quick-create-menu" role="menu" aria-label="Quick create">
            <div className="quick-create-label">Create or open</div>
            {quickCreateItems.map(({ label, to, icon: Icon }) => (
              <button
                key={to}
                type="button"
                role="menuitem"
                className="quick-create-item"
                onClick={() => handleQuickCreate(to)}
              >
                <Icon size={14} aria-hidden="true" />
                <span>{label}</span>
              </button>
            ))}
          </div>
        )}

        <button
          type="button"
          className="sidebar-search-btn"
          onClick={() => {
            setCreateOpen(false)
            onOpenSearch?.()
          }}
        >
          <Search size={14} aria-hidden="true" />
          <span>Search</span>
          <span className="kbd dark">⌘K</span>
        </button>
      </div>

      <nav className="sidebar-nav" aria-label="Primary navigation">
        <div className="nav-section">
          <p className="nav-label">Sales</p>
          {salesLinks.map(([to, label, Icon]) => (
            <NavLink
              key={to}
              to={to}
              end={to === '/'}
              onClick={onNavigate}
              className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
            >
              <Icon size={16} aria-hidden="true" />
              <span>{label}</span>
            </NavLink>
          ))}
        </div>

        <div className="nav-section">
          <button
            type="button"
            className="nav-group-toggle"
            aria-expanded={outreachOpen}
            onClick={() => setOutreachOpen((open) => !open)}
          >
            <span>Outreach</span>
            {outreachOpen ? <ChevronDown size={13} aria-hidden="true" /> : <ChevronRight size={13} aria-hidden="true" />}
          </button>
          {outreachOpen && (
            <div className="nav-sub-list">
              {outreachLinks.map(([to, label, Icon]) => (
                <NavLink
                  key={to}
                  to={to}
                  onClick={onNavigate}
                  className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
                >
                  <Icon size={15} aria-hidden="true" />
                  <span>{label}</span>
                </NavLink>
              ))}
            </div>
          )}
        </div>

        <div className="nav-section">
          <p className="nav-label">Admin</p>
          <NavLink
            to="/settings"
            onClick={onNavigate}
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <Settings size={16} aria-hidden="true" />
            <span>Settings</span>
          </NavLink>
        </div>
      </nav>

      <div className="sidebar-footer">
        <div className="user-block">
          <div className="user-avatar" aria-hidden="true">{initials(user?.full_name)}</div>
          <div>
            <span>{user?.full_name || 'Mechman User'}</span>
            <small>{user?.role || 'admin'}</small>
          </div>
        </div>
        <button type="button" className="nav-link danger" onClick={logout}>
          <LogOut size={15} aria-hidden="true" />
          <span>Sign out</span>
        </button>
      </div>
    </div>
  )
}
