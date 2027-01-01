import { Building2, CalendarDays, CheckCircle2, Clock3, Loader2, MapPin, Wrench } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { publicApi } from '../api'

const TIME_ZONE = 'Asia/Kolkata'
const bookingDate = new Intl.DateTimeFormat('en-CA', {
  timeZone: TIME_ZONE, year: 'numeric', month: '2-digit', day: '2-digit',
})
const bookingTime = new Intl.DateTimeFormat('en-IN', {
  timeZone: TIME_ZONE, dateStyle: 'full', timeStyle: 'short',
})
const shortDate = new Intl.DateTimeFormat('en-IN', {
  timeZone: TIME_ZONE, weekday: 'long', day: 'numeric', month: 'short',
})

const PRODUCT_INTERESTS = [
  'PowerMill',
  'Fusion CAM',
  'FeatureCAM',
  'PowerShape',
  'Post-Processor / CNC Consulting',
  'License Renewal',
  'General enquiry',
]

const initial = {
  name: '',
  phone: '',
  email: '',
  company: '',
  city: '',
  meeting_date: '',
  start_time: '',
}

export default function BookingForm() {
  const [params] = useSearchParams()
  const [config, setConfig] = useState(null)
  const [form, setForm] = useState(() => ({
    ...initial,
    name: params.get('name') || '',
    phone: params.get('phone') || '',
    company: params.get('company') || '',
    city: params.get('city') || '',
    interest: params.get('interest') || 'General enquiry',
    purpose: params.get('purpose') || 'Meeting requested through the booking form',
  }))
  const [slots, setSlots] = useState([])
  const [slotsRevision, setSlotsRevision] = useState(0)
  const [loadingSlots, setLoadingSlots] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [success, setSuccess] = useState(null)

  const interestOptions = useMemo(() => {
    if (form.interest && !PRODUCT_INTERESTS.includes(form.interest)) {
      return [form.interest, ...PRODUCT_INTERESTS]
    }
    return PRODUCT_INTERESTS
  }, [form.interest])

  useEffect(() => {
    publicApi.get('/api/public/config')
      .then(({ data }) => setConfig(data))
      .catch(() => setError('Booking form is temporarily unavailable.'))
  }, [])

  useEffect(() => {
    if (!form.meeting_date) {
      setSlots([])
      setLoadingSlots(false)
      return
    }
    let active = true
    setLoadingSlots(true)
    setForm((value) => ({ ...value, start_time: '' }))
    publicApi.get('/api/public/slots', { params: { date: form.meeting_date } })
      .then(({ data }) => active && setSlots(data))
      .catch(() => { if (active) { setSlots([]); setError('Could not load available times. Please try another date.') } })
      .finally(() => active && setLoadingSlots(false))
    return () => { active = false }
  }, [form.meeting_date, slotsRevision])

  const today = Date.now()
  const minDate = bookingDate.format(today)
  const maxDate = bookingDate.format(today + (config?.booking_horizon_days ?? 60) * 86_400_000)
  const selectedLabel = useMemo(
    () => slots.find((slot) => slot.start_time === form.start_time)?.label,
    [slots, form.start_time],
  )
  const set = (key) => (event) => setForm((value) => ({ ...value, [key]: event.target.value }))

  async function submit(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const company = form.company.trim()
      const city = form.city.trim()
      const contextBits = [company && `Company: ${company}`, city && `City: ${city}`].filter(Boolean)
      const payload = {
        ...form,
        company,
        city,
        purpose: contextBits.length ? `${contextBits.join(' · ')} — ${form.purpose}` : form.purpose,
      }
      const { data } = await publicApi.post('/api/public/meetings', payload)
      setSuccess(data)
    } catch (requestError) {
      const detail = requestError.response?.data?.detail
      setError(Array.isArray(detail) ? detail[0]?.msg : detail || 'Could not submit the meeting request.')
      if (requestError.response?.status === 409) {
        setForm((value) => ({ ...value, start_time: '' }))
        setSlotsRevision((revision) => revision + 1)
      }
    } finally {
      setBusy(false)
    }
  }

  const shellStyle = {
    background: 'var(--bg-canvas)',
    minHeight: '100vh',
  }

  const cardStyle = {
    border: '1px solid var(--border-default)',
    borderRadius: 14,
    background: 'var(--bg-surface)',
    boxShadow: '0 1px 3px rgba(16, 26, 47, 0.05)',
  }

  if (success) {
    return (
      <div className="booking-shell" style={shellStyle}>
        <div className="success-card" style={{ ...cardStyle, maxWidth: 600 }}>
          <CheckCircle2 size={44} />
          <span className="eyebrow">REQUEST #{success.meeting_id}</span>
          <h1>Your meeting is requested.</h1>
          <p>{bookingTime.format(new Date(success.start_at))} IST</p>
          <div className="info-strip" style={{ border: '1px solid var(--border-default)', background: 'var(--bg-subtle)' }}>
            <MapPin size={18} />
            Mechman Solutions · Vadodara
          </div>
          <p className="muted">We’ll confirm it on WhatsApp or phone and send a reminder before your call.</p>
        </div>
      </div>
    )
  }

  return (
    <div className="booking-shell" style={shellStyle}>
      <header className="booking-header" style={{ maxWidth: 700, color: 'var(--text-primary)', marginBottom: 20 }}>
        <div className="brand-mark">MS</div>
        <div>
          <strong style={{ color: 'var(--text-primary)', fontSize: 16 }}>Mechman Solutions</strong>
          <span style={{ color: 'var(--text-secondary)' }}>Authorized Autodesk CAM &amp; CNC Partner · Vadodara</span>
        </div>
      </header>

      <form className="booking-card simple-booking" style={cardStyle} onSubmit={submit}>
        <div className="form-intro" style={{ paddingBottom: 18, borderBottom: '1px solid var(--border-subtle)' }}>
          <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8, marginBottom: 8 }}>
            <span className="badge badge-accent">BOOK A CONSULTATION</span>
            <span className="badge badge-neutral">IST · Mon–Sat</span>
          </div>
          <h1 style={{ fontSize: 'clamp(26px, 3.2vw, 34px)' }}>Schedule a CAM &amp; CNC demo.</h1>
          <p style={{ marginBottom: 0 }}>Share your details and pick a convenient time. Our engineering team will confirm on WhatsApp.</p>
        </div>

        {error && <div className="alert error" role="alert">{error}</div>}

        <div className="form-grid" style={{ marginTop: 22 }}>
          <label>
            Full name *
            <input value={form.name} onChange={set('name')} autoComplete="name" placeholder="Your full name" required />
          </label>
          <label>
            Phone number *
            <input value={form.phone} onChange={set('phone')} inputMode="tel" autoComplete="tel" placeholder="+91 98765 43210" required />
          </label>
          <label className="span-2">
            Email address *
            <input type="email" value={form.email} onChange={set('email')} autoComplete="email" placeholder="name@company.com" required />
          </label>

          <label>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
              <Building2 size={13} /> Company <span className="optional-label">Optional</span>
            </span>
            <input value={form.company} onChange={set('company')} autoComplete="organization" placeholder="Company or workshop name" />
          </label>
          <label>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
              <MapPin size={13} /> City <span className="optional-label">Optional</span>
            </span>
            <input value={form.city} onChange={set('city')} autoComplete="address-level2" placeholder="e.g. Vadodara, Pune, Rajkot" />
          </label>

          <label className="span-2">
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
              <Wrench size={13} /> CAM / Product Interest
            </span>
            <select aria-label="CAM / Product Interest" value={form.interest} onChange={set('interest')}>
              {interestOptions.map((option) => (
                <option key={option} value={option}>{option}</option>
              ))}
            </select>
          </label>

          <label>
            Meeting date *
            <input
              type="date"
              min={minDate}
              max={maxDate}
              value={form.meeting_date}
              onChange={(event) => { setError(''); set('meeting_date')(event) }}
              disabled={busy}
              required
            />
          </label>

          <div className="field">
            <span>Meeting time (IST) *</span>
            <div className="slots">
              {loadingSlots ? (
                <span className="muted"><Loader2 className="spin" size={16} /> Loading…</span>
              ) : slots.length ? slots.map((slot) => (
                <button
                  type="button"
                  key={slot.start_time}
                  disabled={busy}
                  aria-pressed={form.start_time === slot.start_time}
                  className={form.start_time === slot.start_time ? 'slot selected' : 'slot'}
                  onClick={() => setForm((value) => ({ ...value, start_time: slot.start_time }))}
                >
                  <Clock3 size={14} />{slot.label}
                </button>
              )) : (
                <span className="muted">{form.meeting_date ? 'No slots available.' : 'Choose a date first.'}</span>
              )}
            </div>
            <input type="hidden" value={form.start_time} required />
          </div>
        </div>

        <div className="booking-summary" style={{ border: '1px solid var(--border-default)', background: 'var(--bg-subtle)' }}>
          <CalendarDays size={18} />
          <span>{selectedLabel && form.meeting_date
            ? `${shortDate.format(new Date(`${form.meeting_date}T00:00:00+05:30`))} at ${selectedLabel} IST`
            : config?.business_hours || 'Monday–Saturday business hours'}</span>
        </div>

        <button
          className="primary-button wide"
          disabled={busy || loadingSlots || !form.start_time}
        >
          {busy ? 'Submitting…' : 'Book meeting'}
        </button>
        <p className="fine-print">The Mechman Solutions team will confirm your final slot on WhatsApp or phone.</p>
      </form>
    </div>
  )
}
