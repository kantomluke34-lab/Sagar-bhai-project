import {
  AlertTriangle,
  CheckCircle2,
  Clock3,
  Copy,
  History,
  Link2,
  Loader2,
  Radio,
  RefreshCw,
  ShieldCheck,
  Smartphone,
  Unlink,
  Users,
  Webhook,
  XCircle,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import api, { API_BASE_URL } from '../api'
import ConfirmDialog from '../components/ConfirmDialog'
import { PageTitle } from './Dashboard'

const ALLOWED_META_ORIGINS = new Set(['https://www.facebook.com', 'https://web.facebook.com'])
const META_SDK_SRC = 'https://connect.facebook.net/en_US/sdk.js'

const first = (...values) => values.find((value) => value !== undefined && value !== null && value !== '')
const yes = (value) => value === true || ['connected', 'configured', 'ready', 'active', 'verified', 'reconnected'].includes(String(value || '').toLowerCase())
const when = (value) => value ? new Date(value).toLocaleString('en-IN', {
  dateStyle: 'medium',
  timeStyle: 'short',
  timeZone: 'Asia/Kolkata',
}) : 'Never'
const humanStatus = (value) => String(value || 'not_started').replaceAll('_', ' ')

function HealthItem({ label, value, healthy }) {
  return <div className={`health-item ${healthy ? 'healthy' : 'unhealthy'}`}><span>{healthy ? <CheckCircle2 /> : <XCircle />}</span><div><small>{label}</small><strong>{value}</strong></div></div>
}

function loadMetaSdk() {
  if (typeof window === 'undefined') return Promise.reject(new Error('Browser environment required.'))
  if (window.FB && typeof window.FB.init === 'function') return Promise.resolve(window.FB)

  return new Promise((resolve, reject) => {
    const timeoutId = window.setTimeout(() => {
      reject(new Error('Meta JS SDK timed out. Check that connect.facebook.net is not blocked by an ad blocker.'))
    }, 15000)

    const finish = () => {
      window.clearTimeout(timeoutId)
      if (window.FB && typeof window.FB.init === 'function') resolve(window.FB)
      else reject(new Error('Meta JS SDK loaded without initializing FB.'))
    }

    const previousInit = window.fbAsyncInit
    window.fbAsyncInit = () => {
      if (typeof previousInit === 'function') {
        try { previousInit() } catch {}
      }
      finish()
    }

    const existing = document.getElementById('facebook-jssdk')
    if (existing) {
      if (window.FB) finish()
      else existing.addEventListener('error', () => {
        window.clearTimeout(timeoutId)
        reject(new Error('Failed to load Meta JS SDK from connect.facebook.net.'))
      }, { once: true })
      return
    }

    const script = document.createElement('script')
    script.id = 'facebook-jssdk'
    script.src = META_SDK_SRC
    script.async = true
    script.defer = true
    script.crossOrigin = 'anonymous'
    script.onerror = () => {
      window.clearTimeout(timeoutId)
      reject(new Error('Failed to load Meta JS SDK. Verify browser extensions or firewall settings.'))
    }
    document.head.appendChild(script)
  })
}

function parseEmbeddedSignupEvent(rawData) {
  let payload = rawData
  if (typeof rawData === 'string') {
    try { payload = JSON.parse(rawData) } catch { return null }
  }
  if (!payload || typeof payload !== 'object' || payload.type !== 'WA_EMBEDDED_SIGNUP') return null

  const finishEvent = String(payload.event || '')
  const data = payload.data && typeof payload.data === 'object' ? payload.data : {}

  // Support both Meta Embedded Signup v4 and v5 payload schemas
  const wabaId = first(
    data.waba_id,
    Array.isArray(data.messaging_account_ids) ? data.messaging_account_ids[0] : null,
  )
  const phoneNumberId = first(
    data.phone_number_id,
    Array.isArray(data.primary_waac_ids) ? data.primary_waac_ids[0] : null,
  )
  const businessId = first(data.business_id, null)
  const isOnBizApp = typeof data.is_on_biz_app === 'boolean'
    ? data.is_on_biz_app
    : finishEvent === 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING'

  return {
    event: finishEvent,
    waba_id: wabaId ? String(wabaId) : null,
    phone_number_id: phoneNumberId ? String(phoneNumberId) : null,
    business_id: businessId ? String(businessId) : null,
    finish_event: finishEvent || null,
    is_on_biz_app: isOnBizApp,
    error_message: data.error_message || data.current_step || null,
  }
}

export default function Waba({ embedded = false }) {
  const [status, setStatus] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)

  const [signupBusy, setSignupBusy] = useState(false)
  const [signupStep, setSignupStep] = useState('')
  const [signupNotice, setSignupNotice] = useState('')
  const [signupError, setSignupError] = useState('')

  const [syncBusy, setSyncBusy] = useState(false)
  const [syncNotice, setSyncNotice] = useState('')
  const [disconnectOpen, setDisconnectOpen] = useState(false)
  const [disconnectBusy, setDisconnectBusy] = useState(false)

  const signupCleanupRef = useRef(null)
  const webhookUrl = `${API_BASE_URL || window.location.origin}/webhook`

  async function load() {
    setLoading(true); setError(''); setStatus(null)
    try { const { data } = await api.get('/api/waba/status'); setStatus(data) }
    catch (requestError) { setError(requestError.response?.data?.detail || 'Could not load WABA status.') }
    finally { setLoading(false) }
  }

  useEffect(() => {
    load()
    return () => {
      if (typeof signupCleanupRef.current === 'function') signupCleanupRef.current()
    }
  }, [])

  async function copyWebhook() {
    await navigator.clipboard.writeText(webhookUrl)
    setCopied(true)
    setTimeout(() => setCopied(false), 1800)
  }

  async function startEmbeddedSignup() {
    if (signupBusy) return
    if (typeof signupCleanupRef.current === 'function') signupCleanupRef.current()

    setSignupBusy(true)
    setSignupError('')
    setSignupNotice('')
    setSignupStep('Step 1/4: Loading Meta Embedded Signup configuration…')

    try {
      const { data: cfg } = await api.get('/api/waba/embedded-signup/config')
      if (!cfg?.configured || !cfg.app_id || !cfg.config_id) {
        setSignupError('Meta Embedded Signup is not configured on the server yet. Ask your administrator to set META_APP_ID and META_EMBEDDED_SIGNUP_CONFIG_ID.')
        setSignupStep('')
        setSignupBusy(false)
        return
      }

      setSignupStep('Step 2/4: Initializing Meta JS SDK…')
      const FB = await loadMetaSdk()
      FB.init({
        appId: String(cfg.app_id),
        autoLogAppEvents: true,
        xfbml: false,
        version: cfg.api_version || 'v21.0',
      })

      setSignupStep('Step 3/4: Complete onboarding in the Meta popup window…')

      let settled = false
      let authCode = null
      let sessionInfo = null
      let graceTimer = null

      const cleanup = () => {
        window.removeEventListener('message', onMetaMessage)
        if (graceTimer) {
          window.clearTimeout(graceTimer)
          graceTimer = null
        }
        signupCleanupRef.current = null
      }

      const completeOnboarding = async () => {
        if (settled) return
        settled = true
        cleanup()
        if (!sessionInfo?.waba_id || !sessionInfo?.phone_number_id) {
          setSignupError(
            'Meta did not return WABA and phone number details. Ensure popups are allowed and complete the WhatsApp Business App linking step.',
          )
          setSignupStep('')
          setSignupBusy(false)
          return
        }
        setSignupStep('Step 4/4: Linking WhatsApp Business Account & starting Coexistence sync…')
        try {
          const { data: result } = await api.post('/api/waba/embedded-signup/complete', {
            code: authCode,
            waba_id: sessionInfo.waba_id,
            phone_number_id: sessionInfo.phone_number_id,
            business_id: sessionInfo.business_id || null,
            finish_event: sessionInfo.finish_event || null,
            is_on_biz_app: Boolean(sessionInfo.is_on_biz_app),
          })
          const syncParts = []
          if (result?.subscribed) syncParts.push('webhook subscribed')
          if (result?.contacts_sync?.status === 'requested') syncParts.push('contacts sync initiated')
          if (result?.history_sync?.status === 'requested') syncParts.push('6-month history sync initiated')
          const warnings = []
          if (result?.subscribe_error) warnings.push(`Webhook subscribe warning: ${result.subscribe_error}`)
          if (result?.contacts_sync?.status === 'failed' || result?.contacts_sync?.status === 'declined') {
            warnings.push(`Contacts sync: ${result.contacts_sync.status}`)
          }
          if (result?.history_sync?.status === 'failed' || result?.history_sync?.status === 'declined') {
            warnings.push(`History sync: ${result.history_sync.status}`)
          }
          setSignupNotice(
            `WhatsApp Business connected successfully${syncParts.length ? ` (${syncParts.join(', ')})` : ''}.`,
          )
          if (warnings.length) setSignupError(warnings.join(' · '))
          setSignupStep('')
          await load()
        } catch (requestError) {
          const detail = requestError.response?.data?.detail
          setSignupError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not complete Meta Embedded Signup.')
          setSignupStep('')
        } finally {
          setSignupBusy(false)
        }
      }

      const tryComplete = () => {
        if (settled || !authCode) return
        if (sessionInfo) {
          void completeOnboarding()
          return
        }
        // Meta can deliver WA_EMBEDDED_SIGNUP slightly after FB.login returns; wait briefly before completing
        if (!graceTimer) {
          graceTimer = window.setTimeout(() => {
            void completeOnboarding()
          }, 1500)
        }
      }

      const onMetaMessage = (event) => {
        if (!ALLOWED_META_ORIGINS.has(event.origin)) return
        const parsed = parseEmbeddedSignupEvent(event.data)
        if (!parsed) return

        if (parsed.event === 'CANCEL') {
          if (settled) return
          settled = true
          cleanup()
          setSignupError(
            parsed.error_message
              ? `Meta onboarding was cancelled at step: ${parsed.error_message}.`
              : 'Meta Embedded Signup was cancelled before completion.',
          )
          setSignupStep('')
          setSignupBusy(false)
          return
        }

        if (parsed.event === 'ERROR') {
          if (settled) return
          settled = true
          cleanup()
          setSignupError(parsed.error_message || 'Meta reported an error during Embedded Signup.')
          setSignupStep('')
          setSignupBusy(false)
          return
        }

        if (parsed.event.startsWith('FINISH')) {
          sessionInfo = parsed
          tryComplete()
        }
      }

      window.addEventListener('message', onMetaMessage)
      signupCleanupRef.current = cleanup

      // Meta JS SDK requires a plain synchronous function for FB.login callback
      FB.login(
        (response) => {
          if (settled) return
          const code = response?.authResponse?.code
          if (code) {
            authCode = code
            tryComplete()
          } else {
            settled = true
            cleanup()
            setSignupError('Meta authorization was not completed. Ensure popups are allowed and try again.')
            setSignupStep('')
            setSignupBusy(false)
          }
        },
        {
          config_id: String(cfg.config_id),
          response_type: 'code',
          override_default_response_type: true,
          extras: {
            setup: {},
            featureType: 'whatsapp_business_app_onboarding',
            sessionInfoVersion: '3',
          },
        },
      )
    } catch (requestError) {
      if (typeof signupCleanupRef.current === 'function') signupCleanupRef.current()
      const detail = requestError.response?.data?.detail
      setSignupError(
        Array.isArray(detail)
          ? detail[0]?.msg
          : detail || requestError.message || 'Could not start Meta Embedded Signup.',
      )
      setSignupStep('')
      setSignupBusy(false)
    }
  }

  async function triggerSync(syncType = 'both') {
    setSyncBusy(true)
    setSignupError('')
    setSyncNotice('')
    try {
      const { data } = await api.post('/api/waba/coexistence/sync', { sync_type: syncType })
      const summary = data?.results && typeof data.results === 'object'
        ? Object.entries(data.results).map(([k, v]) => `${humanStatus(k)}: ${typeof v === 'object' ? (v?.status || 'requested') : v}`).join(' · ')
        : 'Sync requested.'
      setSyncNotice(`Coexistence sync triggered (${summary}).`)
      await load()
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setSignupError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not trigger Coexistence sync.')
    } finally {
      setSyncBusy(false)
    }
  }

  async function disconnectCoexistence() {
    setDisconnectBusy(true)
    setSignupError('')
    setSignupNotice('')
    try {
      await api.post('/api/waba/coexistence/disconnect')
      setDisconnectOpen(false)
      setSignupNotice('WhatsApp Coexistence connection disconnected.')
      await load()
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      const msg = Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not disconnect WhatsApp Coexistence.'
      setSignupError(msg)
      throw new Error(msg)
    } finally {
      setDisconnectBusy(false)
    }
  }

  const connection = first(status?.status, status?.connection_status, status?.connected ? 'connected' : status?.configured ? 'configured' : '', 'unknown')
  const connected = yes(status?.configured) || yes(status?.connected) || yes(connection)
  const phone = first(status?.display_phone_number, status?.phone_number, status?.phone_number_id, status?.verified_name, 'Not reported')
  const quality = first(status?.quality_rating, status?.quality, 'Not reported')
  const messagingLimit = first(status?.messaging_limit_tier, 'Not reported')
  const appConfigured = first(status?.signature_validation_configured, status?.app_secret_configured, status?.webhook_signature_configured, status?.signature_verification, false)
  const verifyConfigured = first(status?.webhook_verification_configured, status?.verify_token_configured, status?.webhook_verify_token_configured, false)

  const connectionMode = status?.connection_mode || 'cloud_api_only'
  const isCoexistence = connectionMode === 'coexistence'
  const effectiveMps = status?.effective_mps_cap || (isCoexistence ? 20 : 80)
  const connectionStatus = status?.connection_status || (connected ? 'connected' : 'disconnected')
  const isDbConnected = status?.connection_source === 'database' && !['disconnected', 'offboarded'].includes(String(connectionStatus).toLowerCase())
  const isOffboarded = ['offboarded', 'disconnected'].includes(String(connectionStatus).toLowerCase()) && status?.connection_source === 'database'

  return <>
    {!embedded && <PageTitle kicker="META WHATSAPP CLOUD API" title="WABA status" subtitle="Connection health, sender identity, webhook readiness, and Coexistence onboarding." action={<button className="secondary-button" onClick={load}><RefreshCw size={16} />Refresh</button>} />}
    {embedded && (
      <div className="settings-tab-actions">
        <button className="secondary-button compact" onClick={load}><RefreshCw size={15} />Refresh WhatsApp settings</button>
      </div>
    )}
    {error && <div className="alert error">{error}</div>}
    <section className={`waba-hero ${connected ? 'connected' : ''}`}>
      <div className="waba-icon"><Radio /></div>
      <div>
        <span className="eyebrow">{connected ? 'CONFIGURED' : loading ? 'CHECKING' : error ? 'STATUS UNAVAILABLE' : 'ACTION REQUIRED'}</span>
        <h2>{loading ? 'Checking configuration…' : error ? 'Live WhatsApp status could not be verified.' : connected ? 'WhatsApp credentials are configured.' : 'WhatsApp Business needs attention.'}</h2>
        <p>{phone} · Configuration alone does not verify delivery.</p>
      </div>
      <span className={`status ${connected ? 'status-completed' : 'status-cancelled'}`}>{connection}</span>
    </section>

    {!loading && status && <div className="health-grid">
      <HealthItem label="Cloud API configuration" value={connected ? 'Configured' : 'Not configured'} healthy={connected} />
      <HealthItem label="Phone quality" value={quality} healthy={!/red|blocked|unknown|not reported/i.test(String(quality))} />
      <HealthItem label="24-hour messaging tier" value={String(messagingLimit).replace('TIER_', '').replaceAll('_', ' ')} healthy={!/unknown|not reported|untiered/i.test(String(messagingLimit))} />
      <HealthItem label="App secret" value={yes(appConfigured) ? 'Configured' : 'Check server'} healthy={yes(appConfigured)} />
      <HealthItem label="Webhook verify token" value={yes(verifyConfigured) ? 'Configured' : 'Check server'} healthy={yes(verifyConfigured)} />
    </div>}

    {status?.health_error && <div className="alert error" role="status">{status.health_error}. Configuration is present, but live tier and quality could not be verified.</div>}

    <section className="panel coexistence-panel">
      <div className="coexistence-head">
        <div className="settings-heading billing-heading-clean">
          <Smartphone />
          <div>
            <h2>Tech Provider &amp; WhatsApp Coexistence</h2>
            <p>Keep using your existing WhatsApp Business mobile app alongside Mechman CRM on the same number.</p>
          </div>
        </div>
        <div className="coexistence-badges">
          <span className={`coex-badge ${isCoexistence ? 'mode-coexistence' : 'mode-cloud'}`}>
            {isCoexistence ? `Coexistence · ${effectiveMps} MPS Cap` : `Cloud API Only · ${effectiveMps} MPS`}
          </span>
          {status?.connection_source && (
            <span className={`status ${isOffboarded ? 'status-cancelled' : connected ? 'status-completed' : 'status-requested'}`}>
              {status.connection_source === 'database' ? `DB · ${humanStatus(connectionStatus)}` : 'Env fallback'}
            </span>
          )}
        </div>
      </div>

      {status?.keepalive_warning && (
        <div className="billing-banner level-warning" role="alert">
          <div className="billing-banner-copy">
            <AlertTriangle size={20} />
            <div>
              <strong>14-Day Mobile Keep-Alive Warning</strong>
              <p>
                No WhatsApp Business mobile app echo detected for {status.keepalive_days_idle ?? 10}+ days. Open the WhatsApp Business App on your phone soon so Meta does not automatically offboard Coexistence after 14 days of mobile inactivity.
              </p>
            </div>
          </div>
        </div>
      )}

      {isOffboarded && (
        <div className="billing-banner level-critical" role="alert">
          <div className="billing-banner-copy">
            <AlertTriangle size={20} />
            <div>
              <strong>WhatsApp Coexistence {humanStatus(connectionStatus)}</strong>
              <p>Your WhatsApp Business App link is currently inactive. Reconnect below to restore mobile echo sync and CRM messaging.</p>
            </div>
          </div>
        </div>
      )}

      {signupError && <div className="alert error" role="alert">{signupError}</div>}
      {signupNotice && <div className="alert success" role="status">{signupNotice}</div>}
      {syncNotice && <div className="alert success" role="status">{syncNotice}</div>}
      {signupStep && (
        <div className="alert coex-progress" role="status">
          <Loader2 size={16} className="spin" />
          <span>{signupStep}</span>
        </div>
      )}

      {status && (
        <div className="coex-metrics">
          <div className="coex-metric">
            <span><Users size={14} /> Contacts Sync</span>
            <strong>{humanStatus(status.contacts_sync_status)}</strong>
            <small>{status.onboarded_at ? `Onboarded ${when(status.onboarded_at)}` : 'Runs after Coexistence onboarding'}</small>
          </div>
          <div className="coex-metric">
            <span><History size={14} /> 6-Month History Sync</span>
            <strong>{humanStatus(status.history_sync_status)}</strong>
            <small>
              {status.sync_window_open
                ? `24h sync window open${status.sync_window_expires_at ? ` until ${when(status.sync_window_expires_at)}` : ''}`
                : '24h post-onboarding sync window closed'}
            </small>
          </div>
          <div className={`coex-metric ${status.keepalive_warning ? 'warn' : ''}`}>
            <span><Clock3 size={14} /> 14-Day Mobile Keep-Alive</span>
            <strong>
              {status.keepalive_days_idle != null
                ? `${status.keepalive_days_idle}d idle`
                : isCoexistence ? 'Monitoring' : 'N/A (Cloud API)'}
            </strong>
            <small>Last mobile echo: {when(status.last_echo_at)}</small>
          </div>
        </div>
      )}

      <div className="coex-checklist-card">
        <div className="coex-checklist">
          <strong>Pre-flight checklist before connecting</strong>
          <ul>
            <li>WhatsApp Business App <strong>v2.24.17+</strong> installed and active on your phone</li>
            <li>Logged into Facebook as a <strong>Meta Business Portfolio Full Control Admin</strong></li>
            <li><strong>Browser popups allowed</strong> for this CRM so Meta Embedded Signup can open</li>
          </ul>
          {status?.business_id && <small className="muted">Linked Business Portfolio ID: {status.business_id}</small>}
        </div>
        <div className="coex-actions">
          <button type="button" className="primary-button" disabled={signupBusy} onClick={startEmbeddedSignup}>
            {signupBusy ? <Loader2 size={16} className="spin" /> : <Link2 size={16} />}
            {signupBusy ? 'Connecting…' : 'Connect WhatsApp Business App (Coexistence)'}
          </button>
          {status?.sync_window_open && (
            <button type="button" className="secondary-button" disabled={syncBusy} onClick={() => triggerSync('both')}>
              <RefreshCw size={15} className={syncBusy ? 'spin' : ''} />
              {syncBusy ? 'Syncing…' : 'Retry 24h Contacts & History Sync'}
            </button>
          )}
          {isDbConnected && (
            <button type="button" className="danger-button" disabled={disconnectBusy} onClick={() => setDisconnectOpen(true)}>
              <Unlink size={15} />
              Disconnect Coexistence
            </button>
          )}
        </div>
      </div>
    </section>

    <section className="panel webhook-panel">
      <div className="settings-heading"><Webhook /><div><h2>Meta webhook</h2><p>Use this callback in the Meta App dashboard and subscribe to WhatsApp messages.</p></div></div>
      <label>Callback URL<div className="copy-field"><input readOnly value={webhookUrl} /><button className="secondary-button" onClick={copyWebhook}><Copy size={15} />{copied ? 'Copied' : 'Copy'}</button></div></label>
      <div className="webhook-checks"><span><ShieldCheck />GET verifies the callback challenge</span><span><ShieldCheck />POST receives messages and delivery events</span><span><ShieldCheck />App-secret signature validation runs server-side</span></div>
    </section>

    <ConfirmDialog
      open={disconnectOpen}
      title="Disconnect WhatsApp Coexistence?"
      description="This marks the database Coexistence connection as disconnected. Your mobile WhatsApp Business App will remain untouched, and you can reconnect anytime."
      confirmLabel="Disconnect"
      busy={disconnectBusy}
      onOpenChange={(open) => { if (!disconnectBusy) setDisconnectOpen(open) }}
      onConfirm={disconnectCoexistence}
    />
  </>
}
