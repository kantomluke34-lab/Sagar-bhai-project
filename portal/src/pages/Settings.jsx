import {
  BellRing,
  Bot,
  CheckCircle2,
  ChevronDown,
  ExternalLink,
  Gauge,
  KeyRound,
  RefreshCw,
  RotateCcw,
  Save,
  ShieldCheck,
  Smartphone,
  Wallet,
} from 'lucide-react'
import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import api, { setToken } from '../api'
import ConfirmDialog from '../components/ConfirmDialog'
import { PageTitle } from './Dashboard'
import Waba from './Waba'
import WebhookStatus from './WebhookStatus'

const when = (value) => value ? new Date(value).toLocaleString('en-IN', {
  dateStyle: 'medium',
  timeStyle: 'short',
}) : 'Never'

const money = (value, currency = 'INR', digits = 2) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return 'Not set'
  const symbol = currency === 'INR' ? '₹' : currency === 'USD' ? '$' : currency === 'EUR' ? '€' : `${currency} `
  return `${symbol}${Number(value).toLocaleString('en-IN', { minimumFractionDigits: digits, maximumFractionDigits: digits })}`
}

const SETTINGS_TABS = [
  { id: 'general', label: 'Notifications & Profile', icon: BellRing },
  { id: 'whatsapp', label: 'WhatsApp & Coexistence', icon: Smartphone },
  { id: 'billing', label: 'Billing & Counter', icon: Wallet },
  { id: 'automation', label: 'Automation & Guardrails', icon: Bot },
]

const DELIVERY_PRESETS = [
  {
    id: 'gentle',
    label: 'Gentle',
    subtitle: '15s spacing · 15 msg/min · 80% tier cap',
    values: {
      campaign_delay_seconds: 15,
      pair_gap_seconds: 8,
      max_messages_per_minute: 15,
      portfolio_tier_safety_pct: 80,
    },
  },
  {
    id: 'balanced',
    label: 'Balanced',
    subtitle: '10s spacing · 30 msg/min · 90% tier cap',
    values: {
      campaign_delay_seconds: 10,
      pair_gap_seconds: 6,
      max_messages_per_minute: 30,
      portfolio_tier_safety_pct: 90,
    },
  },
  {
    id: 'high_volume',
    label: 'High Volume',
    subtitle: '6s spacing · 60 msg/min · 95% tier cap',
    values: {
      campaign_delay_seconds: 6,
      pair_gap_seconds: 6,
      max_messages_per_minute: 60,
      portfolio_tier_safety_pct: 95,
    },
  },
]

function activePresetId(rateLimitForm) {
  if (!rateLimitForm) return ''
  const match = DELIVERY_PRESETS.find((preset) => (
    Number(rateLimitForm.campaign_delay_seconds) === preset.values.campaign_delay_seconds
    && Number(rateLimitForm.pair_gap_seconds) === preset.values.pair_gap_seconds
    && Number(rateLimitForm.max_messages_per_minute) === preset.values.max_messages_per_minute
    && Number(rateLimitForm.portfolio_tier_safety_pct) === preset.values.portfolio_tier_safety_pct
  ))
  return match?.id || ''
}

export default function Settings() {
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedTab = searchParams.get('tab')
  const activeTab = SETTINGS_TABS.some((tab) => tab.id === requestedTab) ? requestedTab : 'general'

  const [form, setForm] = useState(null)
  const [days, setDays] = useState('1, 3')
  const [deliveries, setDeliveries] = useState([])
  const [templates, setTemplates] = useState([])
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [password, setPassword] = useState({ current_password: '', new_password: '', confirm_password: '' })
  const [passwordBusy, setPasswordBusy] = useState(false)
  const [passwordError, setPasswordError] = useState('')
  const [passwordNotice, setPasswordNotice] = useState('')

  const [billing, setBilling] = useState(null)
  const [billingSyncing, setBillingSyncing] = useState(false)
  const [billingNotice, setBillingNotice] = useState('')
  const [billingError, setBillingError] = useState('')
  const [resetConfirmOpen, setResetConfirmOpen] = useState(false)
  const [resetBusy, setResetBusy] = useState(false)

  const [rateLimits, setRateLimits] = useState(null)
  const [rateLimitForm, setRateLimitForm] = useState(null)
  const [rateLimitBusy, setRateLimitBusy] = useState(false)
  const [rateLimitNotice, setRateLimitNotice] = useState('')
  const [rateLimitError, setRateLimitError] = useState('')
  const [guardrailsOpen, setGuardrailsOpen] = useState(false)

  const [automationForm, setAutomationForm] = useState(null)
  const [automationPhrasesText, setAutomationPhrasesText] = useState('')
  const [automationBusy, setAutomationBusy] = useState(false)
  const [automationNotice, setAutomationNotice] = useState('')
  const [automationError, setAutomationError] = useState('')

  function selectTab(tabId) {
    const next = new URLSearchParams(searchParams)
    if (tabId === 'general') next.delete('tab')
    else next.set('tab', tabId)
    setSearchParams(next, { replace: true })
  }

  function applyAutomationPayload(payload) {
    if (!payload || typeof payload !== 'object' || !('legacy_cam_bot_enabled' in payload)) return
    const phrases = Array.isArray(payload.custom_auto_reply_phrases) ? payload.custom_auto_reply_phrases : []
    setAutomationForm({
      legacy_cam_bot_enabled: Boolean(payload.legacy_cam_bot_enabled ?? false),
      coexistence_auto_takeover: Boolean(payload.coexistence_auto_takeover ?? true),
      auto_reply_shield_enabled: Boolean(payload.auto_reply_shield_enabled ?? true),
      instant_reply_threshold_seconds: payload.instant_reply_threshold_seconds ?? 3,
      max_auto_replies_per_contact_per_hour: payload.max_auto_replies_per_contact_per_hour ?? 6,
      custom_auto_reply_phrases: phrases,
      default_reopen_template_id: payload.default_reopen_template_id ?? null,
      default_reopen_template_parameters: Array.isArray(payload.default_reopen_template_parameters)
        ? payload.default_reopen_template_parameters
        : [],
    })
    setAutomationPhrasesText(phrases.join('\n'))
  }

  function applyRateLimitsPayload(payload) {
    if (!payload || typeof payload !== 'object' || !('effective' in payload) || !('config' in payload)) return
    setRateLimits(payload)
    setRateLimitForm({
      auto_sync_portfolio_tier: payload.config.auto_sync_portfolio_tier ?? true,
      portfolio_tier_safety_pct: payload.config.portfolio_tier_safety_pct ?? 90,
      manual_24h_recipient_cap: payload.config.manual_24h_recipient_cap ?? 0,
      sender_gap_seconds: payload.config.sender_gap_seconds ?? 1.0,
      pair_gap_seconds: payload.config.pair_gap_seconds ?? 6.0,
      campaign_delay_seconds: payload.config.campaign_delay_seconds ?? 10.0,
      max_messages_per_minute: payload.config.max_messages_per_minute ?? 30,
      marketing_cap_cooldown_hours: payload.config.marketing_cap_cooldown_hours ?? 24,
      enforce_cap_on_all_templates: payload.config.enforce_cap_on_all_templates ?? true,
    })
  }

  function applyBillingPayload(payload) {
    if (!payload || typeof payload !== 'object' || !('messages' in payload) || !('config' in payload)) return
    setBilling(payload)
  }

  useEffect(() => {
    Promise.all([
      api.get('/api/settings/notifications'),
      api.get('/api/settings/notifications/deliveries'),
    ]).then(([settingsResponse, deliveriesResponse]) => {
      setForm(settingsResponse.data)
      setDays((settingsResponse.data.followup_days || []).join(', '))
      setDeliveries(Array.isArray(deliveriesResponse.data) ? deliveriesResponse.data : [])
    }).catch(() => setError('Could not load notification settings.'))
  }, [])

  useEffect(() => {
    api.get('/api/settings/billing').then(({ data }) => applyBillingPayload(data)).catch(() => {})
    api.get('/api/settings/rate-limits').then(({ data }) => applyRateLimitsPayload(data)).catch(() => {})
    api.get('/api/settings/automation').then(({ data }) => applyAutomationPayload(data)).catch(() => {})
  }, [])

  useEffect(() => {
    api.get('/api/templates')
      .then(({ data }) => setTemplates(
        Array.isArray(data)
          ? data.filter((item) => item.status === 'APPROVED' && !['IMAGE', 'VIDEO', 'DOCUMENT'].includes(item.header_format))
          : [],
      ))
      .catch(() => {})
  }, [])

  const set = (key) => (event) => setForm((value) => ({
    ...value,
    [key]: event.target.type === 'checkbox' ? event.target.checked : event.target.value,
  }))

  const templateSelector = (prefix) => {
    const nameKey = `${prefix}_meta_template`
    const languageKey = `${prefix}_meta_language`
    const mappingKey = `${prefix}_meta_parameters`
    const chosen = templates.find((item) => item.name === form[nameKey] && item.language === (form[languageKey] || 'en_US'))
    const count = Math.max(0, ...[...(chosen?.body?.matchAll(/\{\{(\d+)\}\}/g) || [])].map((item) => Number(item[1])))
    const mapping = form[mappingKey] || ['name']
    return (
      <>
        <label>
          Approved WhatsApp template
          <select
            value={chosen?.id || ''}
            onChange={(event) => {
              const template = templates.find((item) => String(item.id) === event.target.value)
              const variableCount = Math.max(0, ...[...(template?.body?.matchAll(/\{\{(\d+)\}\}/g) || [])].map((item) => Number(item[1])))
              setForm((value) => ({
                ...value,
                [nameKey]: template?.name || '',
                [languageKey]: template?.language || 'en_US',
                [mappingKey]: Array(variableCount).fill('name'),
              }))
            }}
          >
            <option value="">None — free text only within the 24-hour reply window</option>
            {templates.map((item) => <option key={item.id} value={item.id}>{item.name} ({item.language})</option>)}
          </select>
          <small>
            {chosen
              ? 'This approved message is sent instead of the free text above.'
              : form[nameKey]
                ? `Saved template ${form[nameKey]} is unavailable or not approved; select another.`
                : 'Select an approved template to send outside the 24-hour reply window.'}
          </small>
        </label>
        {chosen && <p className="muted">{chosen.body}</p>}
        {chosen && Array.from({ length: count }, (_, index) => (
          <label key={index}>
            Value for {`{{${index + 1}}}`}
            <select
              value={mapping[index] || ''}
              onChange={(event) => setForm((value) => ({
                ...value,
                [mappingKey]: Array.from({ length: count }, (_, position) => position === index ? event.target.value : mapping[position] || 'name'),
              }))}
            >
              <option value="">Choose value</option>
              {(prefix === 'reminder' ? ['name', 'date', 'time', 'minutes'] : ['name', 'date', 'time', 'days']).map((value) => (
                <option key={value}>{value}</option>
              ))}
            </select>
          </label>
        ))}
      </>
    )
  }

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    setNotice('')
    const followupDays = days.split(',').map((value) => Number(value.trim())).filter(Boolean)
    try {
      const normalized = { ...form }
      for (const prefix of ['reminder', 'followup']) {
        const mappingKey = `${prefix}_meta_parameters`
        const template = templates.find((item) => item.name === form[`${prefix}_meta_template`] && item.language === (form[`${prefix}_meta_language`] || 'en_US'))
        if (!normalized[mappingKey] && template) {
          const count = Math.max(0, ...[...(template.body?.matchAll(/\{\{(\d+)\}\}/g) || [])].map((item) => Number(item[1])))
          normalized[mappingKey] = Array(count).fill('name')
        }
      }
      const { data } = await api.put('/api/settings/notifications', {
        ...normalized,
        reminder_minutes_before: Number(form.reminder_minutes_before),
        followup_days: followupDays,
      })
      setForm(data)
      setDays(data.followup_days.join(', '))
      setNotice('Notification settings saved.')
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not save settings.')
    } finally {
      setBusy(false)
    }
  }

  async function syncMetaBilling() {
    setBillingSyncing(true); setBillingError(''); setBillingNotice('')
    try {
      const { data } = await api.post('/api/settings/billing/sync')
      applyBillingPayload(data)
      setBillingNotice('Synced billing and pricing analytics with Meta.')
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setBillingError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Meta billing sync failed.')
    } finally {
      setBillingSyncing(false)
    }
  }

  async function confirmResetBillingCounter() {
    setResetBusy(true); setBillingError(''); setBillingNotice('')
    try {
      const { data } = await api.post('/api/settings/billing/reset-counter')
      applyBillingPayload(data)
      setResetConfirmOpen(false)
      setBillingNotice('Message counter reset from now.')
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      const message = Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not reset the message counter.'
      setBillingError(message)
      throw new Error(message)
    } finally {
      setResetBusy(false)
    }
  }

  async function saveRateLimits(event) {
    event.preventDefault()
    if (!rateLimitForm) return
    setRateLimitBusy(true); setRateLimitError(''); setRateLimitNotice('')
    try {
      const { data } = await api.put('/api/settings/rate-limits', {
        auto_sync_portfolio_tier: Boolean(rateLimitForm.auto_sync_portfolio_tier),
        portfolio_tier_safety_pct: Number(rateLimitForm.portfolio_tier_safety_pct),
        manual_24h_recipient_cap: Number(rateLimitForm.manual_24h_recipient_cap),
        sender_gap_seconds: Number(rateLimitForm.sender_gap_seconds),
        pair_gap_seconds: Number(rateLimitForm.pair_gap_seconds),
        campaign_delay_seconds: Number(rateLimitForm.campaign_delay_seconds),
        max_messages_per_minute: Number(rateLimitForm.max_messages_per_minute),
        marketing_cap_cooldown_hours: Number(rateLimitForm.marketing_cap_cooldown_hours),
        enforce_cap_on_all_templates: Boolean(rateLimitForm.enforce_cap_on_all_templates),
      })
      applyRateLimitsPayload(data)
      setRateLimitNotice('Meta rate-limiting policy saved and applied immediately across all senders.')
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setRateLimitError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not save rate-limit settings.')
    } finally {
      setRateLimitBusy(false)
    }
  }

  async function saveAutomation(event) {
    event.preventDefault()
    if (!automationForm) return
    setAutomationBusy(true); setAutomationError(''); setAutomationNotice('')
    const parsedPhrases = [...new Set(
      automationPhrasesText
        .split(/[\n,]+/)
        .map((item) => item.trim())
        .filter(Boolean),
    )]
    try {
      const { data } = await api.put('/api/settings/automation', {
        legacy_cam_bot_enabled: Boolean(automationForm.legacy_cam_bot_enabled),
        coexistence_auto_takeover: Boolean(automationForm.coexistence_auto_takeover),
        auto_reply_shield_enabled: Boolean(automationForm.auto_reply_shield_enabled),
        instant_reply_threshold_seconds: Number(automationForm.instant_reply_threshold_seconds),
        max_auto_replies_per_contact_per_hour: Number(automationForm.max_auto_replies_per_contact_per_hour),
        custom_auto_reply_phrases: parsedPhrases,
        default_reopen_template_id: automationForm.default_reopen_template_id ? Number(automationForm.default_reopen_template_id) : null,
        default_reopen_template_parameters: automationForm.default_reopen_template_id
          ? (automationForm.default_reopen_template_parameters || [])
          : [],
      })
      applyAutomationPayload(data)
      setAutomationNotice('Automation & Coexistence safety settings saved.')
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setAutomationError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not save automation settings.')
    } finally {
      setAutomationBusy(false)
    }
  }

  async function changePassword(event) {
    event.preventDefault()
    setPasswordBusy(true); setPasswordError(''); setPasswordNotice('')
    if (password.new_password !== password.confirm_password) {
      setPasswordError('New passwords do not match.'); setPasswordBusy(false); return
    }
    try {
      const { data } = await api.post('/api/auth/change-password', password)
      if (data?.access_token && typeof setToken === 'function') setToken(data.access_token)
      setPassword({ current_password: '', new_password: '', confirm_password: '' })
      setPasswordNotice(data.message || 'Password changed successfully.')
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setPasswordError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Password could not be changed.')
    } finally { setPasswordBusy(false) }
  }

  if (!form) return <div className="screen-center">{error || 'Loading settings…'}</div>

  const currency = billing?.currency || 'INR'
  const selectedPreset = activePresetId(rateLimitForm)
  const reopenTemplate = automationForm
    ? templates.find((item) => Number(item.id) === Number(automationForm.default_reopen_template_id))
    : null
  const reopenVarCount = Math.max(0, ...[...(reopenTemplate?.body?.matchAll(/\{\{(\d+)\}\}/g) || [])].map((item) => Number(item[1])))
  const showGuardrailsExpanded = guardrailsOpen || !automationForm

  return (
    <>
      <PageTitle
        kicker="WORKSPACE SETTINGS"
        title="Settings"
        subtitle="Configure meeting outreach, WhatsApp Coexistence, Meta billing telemetry, and automation guardrails."
      />

      <div className="settings-shell">
        <div className="settings-tabs folder-tabs" role="tablist" aria-label="Settings sections">
          {SETTINGS_TABS.map((tab) => {
            const Icon = tab.icon
            const isActive = activeTab === tab.id
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                id={`settings-tab-${tab.id}`}
                aria-selected={isActive}
                aria-controls={`settings-panel-${tab.id}`}
                className={isActive ? 'settings-tab folder-tab active' : 'settings-tab folder-tab'}
                onClick={() => selectTab(tab.id)}
              >
                <Icon size={15} />
                <span>{tab.label}</span>
                {tab.id === 'billing' && billing?.balance?.recharge_required && (
                  <span className="badge badge-warning">Low</span>
                )}
                {tab.id === 'automation' && rateLimits?.sender_cooldown?.active && (
                  <span className="badge badge-danger">Cooldown</span>
                )}
              </button>
            )
          })}
        </div>

        <div
          id={`settings-panel-${activeTab}`}
          role="tabpanel"
          aria-labelledby={`settings-tab-${activeTab}`}
          className="folder-panel"
        >
          {activeTab === 'general' && (
            <>
              <form className="settings-grid" onSubmit={save}>
                <section className="panel settings-panel">
                  <div className="settings-heading">
                    <BellRing />
                    <div>
                      <h2>Meeting reminder</h2>
                      <p>Send before confirmed or scheduled calls.</p>
                    </div>
                  </div>
                  <label className="toggle-row">
                    <span>
                      <strong>Enable reminders</strong>
                      <small>Pause without deleting your template.</small>
                    </span>
                    <input type="checkbox" checked={form.reminder_enabled} onChange={set('reminder_enabled')} />
                  </label>
                  <label>
                    Minutes before the meeting
                    <input type="number" min="15" max="1440" value={form.reminder_minutes_before} onChange={set('reminder_minutes_before')} required />
                    <small>Minutes prior to start time, from 15 to 1440.</small>
                  </label>
                  <label>
                    Reminder message
                    <textarea rows="6" value={form.reminder_template} onChange={set('reminder_template')} required />
                  </label>
                  {templateSelector('reminder')}
                </section>

                <section className="panel settings-panel">
                  <div className="settings-heading">
                    <CheckCircle2 />
                    <div>
                      <h2>Meeting follow-ups</h2>
                      <p>Send after confirmed, scheduled, or completed calls.</p>
                    </div>
                  </div>
                  <label className="toggle-row">
                    <span>
                      <strong>Enable follow-ups</strong>
                      <small>Each configured delay sends once.</small>
                    </span>
                    <input type="checkbox" checked={form.followup_enabled} onChange={set('followup_enabled')} />
                  </label>
                  <label>
                    Days after meeting
                    <input value={days} onChange={(event) => setDays(event.target.value)} placeholder="1, 3" required />
                    <small>Comma-separated days, from 1 to 90.</small>
                  </label>
                  <label>
                    Follow-up message
                    <textarea rows="6" value={form.followup_template} onChange={set('followup_template')} required />
                  </label>
                  {templateSelector('followup')}
                </section>

                <div className="settings-actions span-2">
                  <div>
                    {error && <div className="alert error" role="alert">{error}</div>}
                    {notice && <div className="alert success" role="status">{notice}</div>}
                  </div>
                  <button className="primary-button" disabled={busy}>
                    <Save size={17} />
                    {busy ? 'Saving…' : 'Save settings'}
                  </button>
                </div>
              </form>

              <div className="settings-reference" style={{ marginBottom: 16 }}>
                <strong>Available placeholders</strong>
                <span>{'{name}, {date}, {time}, {minutes}, {days}'}</span>
              </div>

              <section className="panel account-settings">
                <div className="settings-heading">
                  <ShieldCheck />
                  <div>
                    <h2>Account security</h2>
                    <p>Change the password used to access this CRM.</p>
                  </div>
                </div>
                <form className="password-form" onSubmit={changePassword}>
                  <label>
                    Current password
                    <input
                      aria-label="Current password"
                      required
                      type="password"
                      autoComplete="current-password"
                      value={password.current_password}
                      onChange={(event) => setPassword({ ...password, current_password: event.target.value })}
                    />
                  </label>
                  <label>
                    New password
                    <input
                      aria-label="New password"
                      required
                      minLength="10"
                      type="password"
                      autoComplete="new-password"
                      value={password.new_password}
                      onChange={(event) => setPassword({ ...password, new_password: event.target.value })}
                    />
                    <small>Use at least 10 characters.</small>
                  </label>
                  <label>
                    Confirm new password
                    <input
                      aria-label="Confirm new password"
                      required
                      minLength="10"
                      type="password"
                      autoComplete="new-password"
                      value={password.confirm_password}
                      onChange={(event) => setPassword({ ...password, confirm_password: event.target.value })}
                    />
                  </label>
                  <div className="password-actions">
                    <div>
                      {passwordError && <div className="alert error" role="alert">{passwordError}</div>}
                      {passwordNotice && <div className="alert success" role="status">{passwordNotice}</div>}
                    </div>
                    <button className="primary-button" disabled={passwordBusy}>
                      <KeyRound size={17} />
                      {passwordBusy ? 'Changing…' : 'Change password'}
                    </button>
                  </div>
                </form>
              </section>

              <details className="panel">
                <summary style={{ cursor: 'pointer', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, fontWeight: 700 }}>
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                    <ChevronDown size={15} />
                    Recent notification deliveries
                  </span>
                  <span className="badge badge-neutral">{deliveries.length}</span>
                </summary>
                <div className="table-wrap" style={{ marginTop: 14 }}>
                  <table>
                    <thead>
                      <tr>
                        <th>Contact</th>
                        <th>Type</th>
                        <th>Meeting</th>
                        <th>Last attempt</th>
                        <th>Status</th>
                      </tr>
                    </thead>
                    <tbody>
                      {deliveries.map((item) => (
                        <tr key={item.id}>
                          <td>
                            <strong>{item.name}</strong>
                            <small>{item.recipient}</small>
                          </td>
                          <td>{item.notification_key.split('@')[0].replaceAll('_', ' ')}</td>
                          <td>{when(item.start_at)}</td>
                          <td>{when(item.sent_at)}</td>
                          <td>
                            {item.status}
                            <small>{item.error || ''}</small>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {!deliveries.length && <div className="empty">No automated messages attempted yet.</div>}
                </div>
              </details>
            </>
          )}

          {activeTab === 'whatsapp' && (
            <div className="settings-tab-stack">
              <Waba embedded />
              <WebhookStatus embedded />
            </div>
          )}

          {activeTab === 'billing' && (
            billing ? (
              <section className="panel billing-settings-panel">
                <div className="billing-overview-head">
                  <div className="settings-heading billing-heading-clean">
                    <Wallet />
                    <div>
                      <h2>WhatsApp message counter, cost &amp; Meta balance</h2>
                      <p>
                        Polls Meta every {billing.sync?.poll_interval_hours || 6} hours
                        {' · '}Last synced: {when(billing.sync?.last_synced_at)}
                        {billing.sync?.next_sync_at ? ` · Next sync: ${when(billing.sync.next_sync_at)}` : ''}
                      </p>
                    </div>
                  </div>
                  <div className="billing-banner-actions">
                    <button type="button" className="secondary-button compact" onClick={syncMetaBilling} disabled={billingSyncing}>
                      <RefreshCw size={15} className={billingSyncing ? 'spin' : ''} />
                      {billingSyncing ? 'Syncing…' : 'Sync Meta now'}
                    </button>
                    <button type="button" className="secondary-button compact" onClick={() => setResetConfirmOpen(true)}>
                      <RotateCcw size={15} /> Reset counter
                    </button>
                    <a className="primary-button compact" href={billing.balance?.meta_billing_url} target="_blank" rel="noopener noreferrer">
                      Meta Billing Hub <ExternalLink size={14} />
                    </a>
                  </div>
                </div>

                {billingError && <div className="alert error" role="alert">{billingError}</div>}
                {billingNotice && <div className="alert success" role="status">{billingNotice}</div>}
                {billing.sync?.last_error && <div className="alert error">Meta sync note: {billing.sync.last_error}</div>}

                <div className="billing-metrics">
                  <div className={`billing-metric level-${billing.balance?.alert_level || 'healthy'}`}>
                    <span>Meta balance</span>
                    <strong>
                      {billing.balance?.available !== null && billing.balance?.available !== undefined
                        ? money(billing.balance.available, currency)
                        : 'Managed in Meta'}
                    </strong>
                    <small>{billing.balance?.recharge_message}</small>
                  </div>
                  <div className="billing-metric">
                    <span>Total messages sent</span>
                    <strong>{(billing.messages?.total_sent ?? 0).toLocaleString('en-IN')}</strong>
                    <small>
                      {billing.messages?.billable ?? 0} billable · {billing.messages?.free_service ?? 0} free service · {billing.messages?.failed ?? 0} failed
                    </small>
                  </div>
                  <div className="billing-metric">
                    <span>Total messaging cost</span>
                    <strong>{money(billing.costs?.total_cost, currency)}</strong>
                    <small>
                      Direct from Meta: {money(billing.costs?.meta_synced_cost, currency)} · Auto-syncs every {billing.sync?.poll_interval_hours || 6}h
                    </small>
                  </div>
                  <div className="billing-metric">
                    <span>Cost per message</span>
                    <strong>{money(billing.costs?.cost_per_message, currency, 3)}</strong>
                    <small>Per billable message: {money(billing.costs?.cost_per_billable_message, currency, 3)}</small>
                  </div>
                </div>

                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>Category</th>
                        <th>Messages</th>
                        <th>Meta rate / msg</th>
                        <th>Spend</th>
                        <th>Source</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(billing.messages?.by_category || []).map((row) => (
                        <tr key={row.category}>
                          <td><strong style={{ textTransform: 'capitalize' }}>{row.category}</strong></td>
                          <td>{row.count}</td>
                          <td>{money(row.rate, currency, 3)}</td>
                          <td>{money(row.cost, currency)}</td>
                          <td>
                            <span className="badge badge-neutral">
                              {row.source === 'meta_direct' ? 'Direct from Meta' : 'Official Meta India rate'}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            ) : (
              <section className="panel empty">
                <Wallet size={28} />
                <h2>Billing telemetry unavailable</h2>
                <p>Connect your WhatsApp Business Account to sync Meta balance and message counts.</p>
              </section>
            )
          )}

          {activeTab === 'automation' && (
            <div style={{ display: 'grid', gap: 16 }}>
              {automationForm && (
                <section className="panel billing-settings-panel">
                  <div className="settings-heading billing-heading-clean">
                    <Bot />
                    <div>
                      <h2>Automation &amp; Coexistence Safety</h2>
                      <p>Control bot fallbacks, mobile Coexistence handoff, anti-auto-reply loop protection, and 1-click Inbox 24h window re-opening.</p>
                    </div>
                  </div>

                  {automationError && <div className="alert error" role="alert">{automationError}</div>}
                  {automationNotice && <div className="alert success" role="status">{automationNotice}</div>}

                  <form className="billing-card-box" onSubmit={saveAutomation}>
                    <div className="billing-form-grid">
                      <label className="toggle-row span-2">
                        <span>
                          <strong>Legacy Static CAM Bot Fallback</strong>
                          <small>Default OFF. Keeping this disabled prevents unwanted generic bot replies whenever no DM Flow matches an inbound message.</small>
                        </span>
                        <input
                          aria-label="Legacy Static CAM Bot Fallback"
                          type="checkbox"
                          checked={automationForm.legacy_cam_bot_enabled}
                          onChange={(e) => setAutomationForm((v) => ({ ...v, legacy_cam_bot_enabled: e.target.checked }))}
                        />
                      </label>

                      <label className="toggle-row span-2">
                        <span>
                          <strong>Auto-Takeover on WhatsApp Business App Replies</strong>
                          <small>Default ON. Automatically pauses the bot and active DM flows whenever staff reply to a customer from the mobile WhatsApp Business App.</small>
                        </span>
                        <input
                          aria-label="Auto-Takeover on WhatsApp Business App Replies"
                          type="checkbox"
                          checked={automationForm.coexistence_auto_takeover}
                          onChange={(e) => setAutomationForm((v) => ({ ...v, coexistence_auto_takeover: e.target.checked }))}
                        />
                      </label>

                      <label className="toggle-row span-2">
                        <span>
                          <strong>Anti-Auto-Reply Shield</strong>
                          <small>Default ON. Detects automated away/greeting responses from customer WhatsApp Business accounts and skips bot triggers to stop loops.</small>
                        </span>
                        <input
                          aria-label="Anti-Auto-Reply Shield"
                          type="checkbox"
                          checked={automationForm.auto_reply_shield_enabled}
                          onChange={(e) => setAutomationForm((v) => ({ ...v, auto_reply_shield_enabled: e.target.checked }))}
                        />
                      </label>

                      <label>
                        Instant Reply Threshold (seconds)
                        <input
                          aria-label="Instant Reply Threshold (seconds)"
                          type="number"
                          min="0"
                          max="30"
                          required
                          value={automationForm.instant_reply_threshold_seconds}
                          onChange={(e) => setAutomationForm((v) => ({ ...v, instant_reply_threshold_seconds: e.target.value }))}
                        />
                        <small>Replies arriving faster than this after an outbound send are flagged as suspected auto-replies.</small>
                      </label>

                      <label>
                        Max Automated Replies / Contact / Hour
                        <input
                          aria-label="Max Automated Replies / Contact / Hour"
                          type="number"
                          min="1"
                          max="50"
                          required
                          value={automationForm.max_auto_replies_per_contact_per_hour}
                          onChange={(e) => setAutomationForm((v) => ({ ...v, max_auto_replies_per_contact_per_hour: e.target.value }))}
                        />
                        <small>Hourly per-contact circuit breaker protecting against bot loops and spam fatigue.</small>
                      </label>

                      <label className="span-2">
                        Custom Auto-Reply Ignore Phrases
                        <textarea
                          aria-label="Custom Auto-Reply Ignore Phrases"
                          rows="3"
                          placeholder={'One phrase per line or comma-separated\ne.g. Thank you for contacting us, currently unavailable'}
                          value={automationPhrasesText}
                          onChange={(e) => setAutomationPhrasesText(e.target.value)}
                        />
                        <small>Inbound messages matching any phrase here will be tagged as Suspected Auto-Reply and ignored by automation.</small>
                      </label>

                      <label className="span-2">
                        Default 24h Re-open Template
                        <select
                          aria-label="Default 24h Re-open Template"
                          value={automationForm.default_reopen_template_id || ''}
                          onChange={(e) => {
                            const nextId = e.target.value ? Number(e.target.value) : null
                            const tpl = templates.find((item) => item.id === nextId)
                            const count = Math.max(0, ...[...(tpl?.body?.matchAll(/\{\{(\d+)\}\}/g) || [])].map((item) => Number(item[1])))
                            setAutomationForm((v) => ({
                              ...v,
                              default_reopen_template_id: nextId,
                              default_reopen_template_parameters: nextId ? Array(count).fill('{{name}}') : [],
                            }))
                          }}
                        >
                          <option value="">None — let staff pick a template in Inbox</option>
                          {templates.map((item) => (
                            <option key={item.id} value={item.id}>{item.name} ({item.language})</option>
                          ))}
                        </select>
                        <small>Pre-selected when clicking “Re-open 24h Window (Template)” in the Conversations inbox.</small>
                      </label>

                      {reopenTemplate && (
                        <p className="muted span-2">{reopenTemplate.body}</p>
                      )}

                      {reopenTemplate && Array.from({ length: reopenVarCount }, (_, idx) => (
                        <label key={idx}>
                          Default parameter {`{{${idx + 1}}}`}
                          <input
                            aria-label={`Default reopen parameter ${idx + 1}`}
                            value={(automationForm.default_reopen_template_parameters || [])[idx] || ''}
                            placeholder="{{name}}"
                            onChange={(e) => {
                              const next = Array.from(
                                { length: reopenVarCount },
                                (_, pos) => pos === idx ? e.target.value : (automationForm.default_reopen_template_parameters || [])[pos] || '',
                              )
                              setAutomationForm((v) => ({ ...v, default_reopen_template_parameters: next }))
                            }}
                          />
                        </label>
                      ))}
                    </div>
                    <button className="primary-button compact" disabled={automationBusy}>
                      <Save size={15} /> {automationBusy ? 'Saving…' : 'Save automation settings'}
                    </button>
                  </form>
                </section>
              )}

              {rateLimits && rateLimitForm && (
                <section className="panel billing-settings-panel">
                  <button
                    type="button"
                    aria-expanded={showGuardrailsExpanded}
                    onClick={() => setGuardrailsOpen((open) => !open)}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 12,
                      width: '100%',
                      padding: 0,
                      border: 0,
                      background: 'transparent',
                      textAlign: 'left',
                      cursor: 'pointer',
                      color: 'inherit',
                    }}
                  >
                    <div className="settings-heading billing-heading-clean">
                      <Gauge />
                      <div>
                        <h2>Advanced Meta Delivery Guardrails</h2>
                        <p>Meta WhatsApp rate limits &amp; sending pacing</p>
                      </div>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span className={rateLimits.sender_cooldown?.active ? 'badge badge-danger' : 'badge badge-success'}>
                        {rateLimits.sender_cooldown?.active ? 'Cooldown active' : 'Healthy'}
                      </span>
                      <span className="badge badge-neutral">
                        {rateLimits.live?.active_24h_recipients ?? 0}
                        {' / '}
                        {rateLimits.effective?.recipient_24h_cap ? rateLimits.effective.recipient_24h_cap.toLocaleString('en-IN') : 'Unlimited'}
                      </span>
                      <ChevronDown
                        size={18}
                        style={{
                          transform: showGuardrailsExpanded ? 'rotate(180deg)' : 'rotate(0deg)',
                          transition: 'transform 0.15s ease',
                        }}
                      />
                    </div>
                  </button>

                  {showGuardrailsExpanded && (
                    <>
                      {rateLimitError && <div className="alert error" role="alert">{rateLimitError}</div>}
                      {rateLimitNotice && <div className="alert success" role="status">{rateLimitNotice}</div>}

                      <div className="billing-metrics">
                        <div className="billing-metric">
                          <span>24h unique recipients</span>
                          <strong>
                            {rateLimits.live?.active_24h_recipients ?? 0}
                            {' / '}
                            {rateLimits.effective?.recipient_24h_cap ? rateLimits.effective.recipient_24h_cap.toLocaleString('en-IN') : 'Unlimited'}
                          </strong>
                          <small>
                            Tier: {rateLimits.config?.detected_portfolio_tier || 'Auto-detect via WABA health'} · Source: {String(rateLimits.effective?.recipient_24h_cap_source || '').replaceAll('_', ' ')}
                          </small>
                        </div>
                        <div className={`billing-metric ${rateLimits.sender_cooldown?.active ? 'level-critical' : 'level-healthy'}`}>
                          <span>Sender health</span>
                          <strong>{rateLimits.sender_cooldown?.active ? 'Cooldown active' : 'Healthy'}</strong>
                          <small>
                            {rateLimits.sender_cooldown?.active
                              ? `Until ${when(rateLimits.sender_cooldown.until)}`
                              : `Sender gap: ${rateLimits.effective?.sender_gap_seconds}s · Campaign: ${rateLimits.effective?.campaign_delay_seconds}s`}
                          </small>
                        </div>
                        <div className="billing-metric">
                          <span>Pair deferrals</span>
                          <strong>{rateLimits.live?.active_pair_deferrals ?? 0}</strong>
                          <small>Minimum {rateLimits.effective?.pair_gap_seconds ?? 6}s between messages to the same recipient</small>
                        </div>
                        <div className="billing-metric">
                          <span>Frequency cap cooldowns</span>
                          <strong>{rateLimits.live?.active_marketing_caps ?? 0}</strong>
                          <small>Contacts cooling down for {rateLimits.config?.marketing_cap_cooldown_hours ?? 24}h after Meta marketing cap</small>
                        </div>
                      </div>

                      <div style={{ display: 'grid', gap: 8 }}>
                        <strong style={{ fontSize: 12, color: 'var(--muted)', textTransform: 'uppercase', letterSpacing: '0.06em' }}>
                          Sending pace preset
                        </strong>
                        <div className="filter-bar" role="group" aria-label="Delivery pacing presets">
                          {DELIVERY_PRESETS.map((preset) => (
                            <button
                              key={preset.id}
                              type="button"
                              aria-pressed={selectedPreset === preset.id}
                              className={selectedPreset === preset.id ? 'filter-chip active' : 'filter-chip'}
                              onClick={() => setRateLimitForm((v) => ({ ...v, ...preset.values }))}
                              title={preset.subtitle}
                            >
                              {preset.label}
                            </button>
                          ))}
                        </div>
                        <small className="muted">
                          {DELIVERY_PRESETS.find((p) => p.id === selectedPreset)?.subtitle || 'Custom overrides configured below.'}
                        </small>
                      </div>

                      <form className="billing-card-box" onSubmit={saveRateLimits}>
                        <div className="billing-form-grid">
                          <label className="toggle-row span-2">
                            <span>
                              <strong>Auto-sync Meta portfolio messaging tier</strong>
                              <small>Applies a safety margin to your live Meta tier automatically.</small>
                            </span>
                            <input
                              aria-label="Auto-sync Meta portfolio messaging tier"
                              type="checkbox"
                              checked={rateLimitForm.auto_sync_portfolio_tier}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, auto_sync_portfolio_tier: e.target.checked }))}
                            />
                          </label>
                          <label className="toggle-row span-2">
                            <span>
                              <strong>Enforce 24h cap across all business-initiated templates</strong>
                              <small>Covers campaigns, manual inbox templates, meeting reminders, and DM flow fallback templates together.</small>
                            </span>
                            <input
                              aria-label="Enforce 24h cap across all templates"
                              type="checkbox"
                              checked={rateLimitForm.enforce_cap_on_all_templates}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, enforce_cap_on_all_templates: e.target.checked }))}
                            />
                          </label>
                          <label>
                            Portfolio tier safety margin (%)
                            <input
                              aria-label="Portfolio tier safety margin"
                              type="number"
                              min="50"
                              max="100"
                              required
                              value={rateLimitForm.portfolio_tier_safety_pct}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, portfolio_tier_safety_pct: e.target.value }))}
                            />
                          </label>
                          <label>
                            Manual 24h unique recipient cap (0 = auto)
                            <input
                              aria-label="Manual 24h recipient cap"
                              type="number"
                              min="0"
                              max="1000000"
                              required
                              value={rateLimitForm.manual_24h_recipient_cap}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, manual_24h_recipient_cap: e.target.value }))}
                            />
                          </label>
                          <label>
                            Campaign delay (seconds, 6–60)
                            <input
                              aria-label="Campaign delay seconds"
                              type="number"
                              step="1"
                              min="6"
                              max="60"
                              required
                              value={rateLimitForm.campaign_delay_seconds}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, campaign_delay_seconds: e.target.value }))}
                            />
                          </label>
                          <label>
                            Per-recipient pair gap (seconds, min 6)
                            <input
                              aria-label="Pair gap seconds"
                              type="number"
                              step="1"
                              min="6"
                              max="60"
                              required
                              value={rateLimitForm.pair_gap_seconds}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, pair_gap_seconds: e.target.value }))}
                            />
                          </label>
                          <label>
                            Max outbound messages / minute
                            <input
                              aria-label="Max messages per minute"
                              type="number"
                              min="1"
                              max="4800"
                              required
                              value={rateLimitForm.max_messages_per_minute}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, max_messages_per_minute: e.target.value }))}
                            />
                          </label>
                          <label>
                            Per-user marketing cap cooldown (hours, 24–72)
                            <input
                              aria-label="Marketing cap cooldown hours"
                              type="number"
                              min="24"
                              max="72"
                              required
                              value={rateLimitForm.marketing_cap_cooldown_hours}
                              onChange={(e) => setRateLimitForm((v) => ({ ...v, marketing_cap_cooldown_hours: e.target.value }))}
                            />
                          </label>
                        </div>
                        <button className="primary-button compact" disabled={rateLimitBusy}>
                          <Save size={15} /> {rateLimitBusy ? 'Saving…' : 'Save rate-limit policy'}
                        </button>
                      </form>
                    </>
                  )}
                </section>
              )}

              {!automationForm && !rateLimits && (
                <section className="panel empty">
                  <Bot size={28} />
                  <h2>Loading automation settings…</h2>
                  <p>Safety guardrails and delivery pacing controls will appear once loaded.</p>
                </section>
              )}
            </div>
          )}
        </div>
      </div>

      <ConfirmDialog
        open={resetConfirmOpen}
        onOpenChange={(open) => { if (!open && !resetBusy) setResetConfirmOpen(false) }}
        title="Reset message counter?"
        description="Reset the displayed message and cost counter from now? Historical records remain safely stored in PostgreSQL."
        confirmLabel="Reset counter"
        busy={resetBusy}
        onConfirm={confirmResetBillingCounter}
      />
    </>
  )
}
