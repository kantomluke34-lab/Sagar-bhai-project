import { AlertCircle, ArrowRight, ShieldCheck } from 'lucide-react'
import { useState } from 'react'
import { Navigate, useNavigate } from 'react-router-dom'
import { useAuth } from '../contexts/AuthContext'

export default function Login() {
  const { login, user, loading } = useAuth()
  const navigate = useNavigate()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function submit(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      await login(username, password)
      navigate('/', { replace: true })
    } catch (requestError) {
      setError(requestError.response?.data?.detail || 'Unable to sign in')
    } finally {
      setBusy(false)
    }
  }

  if (loading) return <div className="screen-center">Loading dashboard…</div>
  if (user) return <Navigate to="/" replace />

  return (
    <div className="login-shell">
      <section className="login-story">
        <div className="brand light">
          <div className="brand-mark">MS</div>
          <div>
            <strong>Mechman Solutions</strong>
            <span>Sales &amp; Operations CRM</span>
          </div>
        </div>

        <div className="login-story-body">
          <span className="eyebrow">AUTODESK CAM · VADODARA</span>
          <h1>Every enquiry.<br />One clear next step.</h1>
          <p>
            Manage your Autodesk CAM sales pipeline, WhatsApp Coexistence conversations,
            and technical demo bookings from one calm, hairline-clean workspace.
          </p>
          <div className="login-pillars">
            <div className="login-pillar">
              <span className="login-pillar-dot" aria-hidden="true" />
              <span>6-stage deal pipeline with follow-up discipline</span>
            </div>
            <div className="login-pillar">
              <span className="login-pillar-dot" aria-hidden="true" />
              <span>Live WhatsApp inbox with CRM context rail</span>
            </div>
            <div className="login-pillar">
              <span className="login-pillar-dot" aria-hidden="true" />
              <span>Automated technical demo scheduling &amp; reminders</span>
            </div>
          </div>
        </div>

        <small>Program faster. Cut smarter.</small>
      </section>

      <section className="login-form-wrap">
        <form className="login-form" onSubmit={submit}>
          <div className="login-icon" aria-hidden="true"><ShieldCheck size={20} /></div>
          <h2>Welcome back</h2>
          <p>Sign in to your Mechman workspace.</p>
          {error && (
            <div className="alert error" role="alert">
              <AlertCircle size={15} aria-hidden="true" />
              <span>{error}</span>
            </div>
          )}
          <label>
            Username
            <input
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              autoComplete="username"
              placeholder="Enter your username"
              required
            />
          </label>
          <label>
            Password
            <input
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
              placeholder="Enter your password"
              required
            />
          </label>
          <button type="submit" className="primary-button" disabled={busy}>
            {busy ? 'Signing in…' : 'Sign in'}
            <ArrowRight size={16} aria-hidden="true" />
          </button>
        </form>
      </section>
    </div>
  )
}
