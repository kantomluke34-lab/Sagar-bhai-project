import { useEffect, useRef, useState } from 'react'
import { Menu, Search, X } from 'lucide-react'
import { Outlet } from 'react-router-dom'
import CommandPalette from './CommandPalette'
import PwaInstallPrompt from './PwaInstallPrompt'
import Sidebar from './Sidebar'

const compactViewport = () => window.matchMedia?.('(max-width: 760px)')

export default function Layout() {
  const [open, setOpen] = useState(false)
  const [cmdOpen, setCmdOpen] = useState(false)
  const [compact, setCompact] = useState(() => compactViewport()?.matches ?? false)
  const menuButton = useRef(null)

  useEffect(() => {
    const query = compactViewport()
    if (!query) return undefined
    const updateCompactLayout = () => {
      setCompact(query.matches)
      if (!query.matches) setOpen(false)
    }
    query.addEventListener('change', updateCompactLayout)
    return () => query.removeEventListener('change', updateCompactLayout)
  }, [])

  useEffect(() => {
    const handleGlobalShortcuts = (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setOpen(false)
        setCmdOpen((value) => !value)
        return
      }
      if (event.key === 'Escape' && open) {
        setOpen(false)
      }
    }
    window.addEventListener('keydown', handleGlobalShortcuts)
    return () => window.removeEventListener('keydown', handleGlobalShortcuts)
  }, [open])

  function closeMenu() {
    setOpen(false)
    window.setTimeout(() => menuButton.current?.focus(), 0)
  }

  function openSearch() {
    setOpen(false)
    setCmdOpen(true)
  }

  return (
    <div className="app-shell">
      <aside
        id="main-navigation"
        className={`sidebar-wrap ${open ? 'open' : ''}`}
        aria-hidden={compact && !open ? 'true' : undefined}
        inert={compact && !open ? '' : undefined}
      >
        <Sidebar onNavigate={closeMenu} onOpenSearch={openSearch} />
      </aside>
      {open && <button className="scrim" aria-label="Close menu overlay" onClick={closeMenu} />}
      <section className="app-main">
        <header className="mobile-header">
          <div className="brand-mark small">MS</div>
          <strong>Mechman CRM</strong>
          <div className="mobile-header-actions">
            <button
              type="button"
              className="icon-button menu-button"
              aria-label="Search workspace"
              onClick={openSearch}
            >
              <Search size={16} aria-hidden="true" />
            </button>
            <button
              ref={menuButton}
              type="button"
              className="icon-button menu-button"
              aria-label={open ? 'Close menu' : 'Open menu'}
              aria-controls="main-navigation"
              aria-expanded={open}
              onClick={() => setOpen((value) => !value)}
            >
              {open ? <X size={18} aria-hidden="true" /> : <Menu size={18} aria-hidden="true" />}
            </button>
          </div>
        </header>
        <main className="page"><Outlet /></main>
      </section>
      <CommandPalette open={cmdOpen} onClose={() => setCmdOpen(false)} />
      <PwaInstallPrompt />
    </div>
  )
}
