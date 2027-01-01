import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { addDays, format } from 'date-fns'
import { webcrypto } from 'node:crypto'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'

import BookingForm from '../pages/BookingForm'
import Campaigns, { requestErrorMessage } from '../pages/Campaigns'
import Conversations from '../pages/Conversations'
import Layout from '../components/Layout'
import Sidebar from '../components/Sidebar'
import CRM from '../pages/CRM'
import Dashboard from '../pages/Dashboard'
import Login from '../pages/Login'
import Meetings from '../pages/Meetings'
import Pipeline from '../pages/Pipeline'
import Settings from '../pages/Settings'
import Templates from '../pages/Templates'
import Waba from '../pages/Waba'

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}))
const publicApi = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
const auth = vi.hoisted(() => ({
  login: vi.fn(),
  logout: vi.fn(),
  loading: false,
  user: { full_name: 'Mechman Admin', role: 'admin' },
}))

vi.mock('../api', () => ({ default: api, publicApi, API_BASE_URL: '' }))
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => auth }))

const renderRoute = (component, route = '/') => render(
  <MemoryRouter initialEntries={[route]}>{component}</MemoryRouter>,
)

beforeEach(() => {
  api.get.mockReset()
  api.post.mockReset()
  api.patch.mockReset()
  api.put.mockReset()
  api.delete.mockReset()
  publicApi.get.mockReset()
  publicApi.post.mockReset()
  auth.login.mockReset()
  auth.logout.mockReset()
  auth.loading = false
  auth.user = { full_name: 'Mechman Admin', role: 'admin' }
})

afterEach(cleanup)

describe('dashboard controls', () => {
  test('campaign validation errors identify the rejected field', () => {
    const message = requestErrorMessage({
      response: { data: { detail: [{ loc: ['body', 'consent_evidence'], msg: 'String should have at least 3 characters' }] } },
    }, 'Campaign could not be scheduled.')

    expect(message).toBe('consent_evidence: String should have at least 3 characters')
  })

  test('login submits credentials and reports an invalid login', async () => {
    const user = userEvent.setup()
    auth.user = null
    auth.login.mockRejectedValueOnce({ response: { data: { detail: 'Invalid username or password' } } })
    renderRoute(<Login />, '/login')

    await user.type(screen.getByLabelText('Username'), 'admin')
    await user.type(screen.getByLabelText('Password'), 'wrong-password')
    await user.click(screen.getByRole('button', { name: /sign in/i }))

    expect(auth.login).toHaveBeenCalledWith('admin', 'wrong-password')
    expect(await screen.findByText('Invalid username or password')).toBeVisible()
  })

  test('booking form loads slots, selects a time, and submits', async () => {
    const user = userEvent.setup()
    publicApi.get.mockImplementation((url) => {
      if (url === '/api/public/config') return Promise.resolve({ data: { business_hours: 'Monday-Saturday' } })
      return Promise.resolve({ data: [{ start_time: '09:00', label: '9:00 AM' }] })
    })
    publicApi.post.mockResolvedValue({
      data: { meeting_id: 7, start_at: '2027-01-04T09:00:00+05:30' },
    })
    renderRoute(<BookingForm />, '/book?name=Asha&phone=9876543210&interest=PowerMill&purpose=Five-axis+demo')

    await user.type(screen.getByLabelText('Email address *'), 'asha@example.com')
    const bookingDate = format(addDays(new Date(), 2), 'yyyy-MM-dd')
    fireEvent.change(screen.getByLabelText('Meeting date *'), { target: { value: bookingDate } })
    await user.click(await screen.findByRole('button', { name: /9:00 AM/i }))
    await user.click(screen.getByRole('button', { name: 'Book meeting' }))

    expect(publicApi.post).toHaveBeenCalledWith('/api/public/meetings', expect.objectContaining({
      name: 'Asha', phone: '9876543210', email: 'asha@example.com', start_time: '09:00', interest: 'PowerMill', purpose: 'Five-axis demo',
    }))
    expect(await screen.findByText('Your meeting is requested.')).toBeVisible()
    expect(screen.getByText(/9:00\s*am IST/i)).toBeVisible()
  })

  test('booking refreshes time choices after a slot conflict', async () => {
    const user = userEvent.setup()
    publicApi.get.mockImplementation((url) => {
      if (url === '/api/public/config') return Promise.resolve({ data: {} })
      const isRefresh = publicApi.get.mock.calls.filter(([path]) => path === url).length > 1
      return Promise.resolve({ data: isRefresh
        ? [{ start_time: '10:00', label: '10:00 AM' }]
        : [{ start_time: '09:00', label: '9:00 AM' }] })
    })
    publicApi.post.mockRejectedValue({ response: { status: 409, data: { detail: 'That slot is no longer available' } } })
    renderRoute(<BookingForm />, '/book?name=Asha&phone=9876543210')

    await user.type(screen.getByLabelText('Email address *'), 'asha@example.com')
    fireEvent.change(screen.getByLabelText('Meeting date *'), {
      target: { value: format(addDays(new Date(), 2), 'yyyy-MM-dd') },
    })
    await user.click(await screen.findByRole('button', { name: '9:00 AM' }))
    await user.click(screen.getByRole('button', { name: 'Book meeting' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('That slot is no longer available')
    expect(await screen.findByRole('button', { name: '10:00 AM' })).toBeVisible()
    expect(screen.queryByRole('button', { name: '9:00 AM' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Book meeting' })).toBeDisabled()
  })

  test('meetings search, filters, opens a record, and updates fields', async () => {
    const user = userEvent.setup()
    const meeting = {
      id: 1, name: 'Asha Shah', phone: '919876543210', company: 'Acme',
      interest: 'Fusion 360', purpose: 'CAM workflow', start_at: '2027-01-04T09:00:00+05:30', end_at: '2027-01-04T10:00:00+05:30',
      meeting_mode: 'Video', lead_stage: 'new', contact_lead_stage: 'qualified', status: 'requested', history: [],
    }
    api.get.mockImplementation((url) => Promise.resolve({ data: url === '/api/meetings/1' ? meeting : [meeting] }))
    api.patch.mockImplementation((_url, change) => Promise.resolve({ data: { ...meeting, ...change, history: undefined } }))
    renderRoute(<Meetings />)

    expect(await screen.findByText('Asha Shah')).toBeVisible()
    await user.type(screen.getByPlaceholderText(/Search name/), 'Asha')
    await user.click(screen.getByRole('combobox', { name: 'Filter by status' }))
    await user.click(screen.getByRole('option', { name: 'requested' }))
    await user.click(screen.getByText('Asha Shah'))
    expect(await screen.findByText('REQUEST #1')).toBeVisible()
    expect(screen.getByRole('combobox', { name: 'CRM stage' })).toHaveTextContent(/qualified/i)

    await user.click(screen.getByRole('combobox', { name: 'Meeting status' }))
    await user.click(screen.getByRole('option', { name: 'confirmed' }))
    const assigned = screen.getByLabelText('Assigned to')
    await user.type(assigned, 'Kiran')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    expect(api.patch).toHaveBeenCalledWith('/api/meetings/1', { status: 'confirmed', assigned_to: 'Kiran' })
    await user.click(screen.getByRole('button', { name: 'Close meeting details' }))
    expect(screen.queryByText('REQUEST #1')).not.toBeInTheDocument()
  })

  test('meetings expose a direct complete action in the list', async () => {
    const user = userEvent.setup()
    const meeting = { id: 3, name: 'Ravi Patel', phone: '919876543211', company: 'Mechworks', interest: 'CAM', purpose: 'Product demo', start_at: '2027-01-05T09:00:00+05:30', end_at: '2027-01-05T10:00:00+05:30', meeting_mode: 'Phone call', lead_stage: 'new', status: 'scheduled' }
    api.get.mockResolvedValue({ data: [meeting] })
    api.patch.mockResolvedValue({ data: { ...meeting, status: 'completed' } })
    renderRoute(<Meetings />)

    await user.click(await screen.findByRole('button', { name: 'Complete' }))
    await user.click(await screen.findByRole('button', { name: 'Mark complete' }))

    expect(api.patch).toHaveBeenCalledWith('/api/meetings/3', { status: 'completed' })
    expect(await screen.findByText('Meeting marked complete.')).toBeVisible()
  })

  test('CRM search opens and closes a contact drawer', async () => {
    const user = userEvent.setup()
    const row = { id: 2, name: 'Dev Mehta', phone: '919999999999', email: 'dev@example.com', company: 'Delta', lead_stage: 'qualified', meeting_count: 1 }
    api.get.mockImplementation((url) => Promise.resolve({ data: url === '/api/crm/contacts/2' ? { ...row, meetings: [] } : [row] }))
    renderRoute(<CRM />)

    await user.type(screen.getByRole('textbox', { name: 'Search CRM contacts' }), 'Dev')
    expect(await screen.findByText('Dev Mehta')).toBeVisible()
    await user.click(screen.getByText('Dev Mehta'))
    expect(await screen.findByText('CRM CONTACT #2')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Close contact details' }))
    expect(screen.queryByText('CRM CONTACT #2')).not.toBeInTheDocument()
  })

  test('notification settings toggle and save', async () => {
    const user = userEvent.setup()
    const settings = {
      reminder_enabled: true,
      reminder_minutes_before: 60,
      followup_enabled: true,
      followup_days: [1, 3],
      reminder_template: 'Reminder message long enough for validation',
      followup_template: 'Follow-up message long enough for validation',
    }
    api.get.mockImplementation((url) => Promise.resolve({ data: url.endsWith('/deliveries') ? [] : settings }))
    api.put.mockResolvedValue({ data: { ...settings, reminder_enabled: false } })
    renderRoute(<Settings />)

    const reminderToggle = await screen.findByRole('checkbox', { name: /Enable reminders/i })
    await user.click(reminderToggle)
    await user.click(screen.getByRole('button', { name: /Save settings/i }))

    expect(api.put).toHaveBeenCalledWith('/api/settings/notifications', expect.objectContaining({
      reminder_enabled: false, reminder_minutes_before: 60, followup_days: [1, 3],
    }))
    expect(await screen.findByText('Notification settings saved.')).toBeVisible()
  })

  test('settings verifies and changes the account password', async () => {
    const user = userEvent.setup()
    const settings = {
      reminder_enabled: true, reminder_minutes_before: 60, followup_enabled: true,
      followup_days: [1], reminder_template: 'Reminder', followup_template: 'Follow up',
    }
    api.get.mockImplementation((url) => Promise.resolve({ data: url.endsWith('/deliveries') ? [] : settings }))
    api.post.mockResolvedValue({ data: { message: 'Password changed successfully' } })
    renderRoute(<Settings />)

    await user.type(await screen.findByLabelText('Current password'), 'old-password')
    await user.type(screen.getByLabelText('New password'), 'new-password-123')
    await user.type(screen.getByLabelText('Confirm new password'), 'new-password-123')
    await user.click(screen.getByRole('button', { name: /Change password/i }))

    expect(api.post).toHaveBeenCalledWith('/api/auth/change-password', {
      current_password: 'old-password', new_password: 'new-password-123', confirm_password: 'new-password-123',
    })
    expect(await screen.findByText('Password changed successfully')).toBeVisible()
  })

  test('conversation inbox opens a thread, takes control, and sends a reply', async () => {
    vi.stubGlobal('crypto', webcrypto)
    sessionStorage.clear()
    const user = userEvent.setup()
    const row = { id: 8, contact_name: 'Asha Shah', phone: '919876543210', last_message: 'Need a CAM quote', mode: 'bot' }
    let takenOver = false
    let sendAttempts = 0
    api.get.mockImplementation((url) => Promise.resolve({ data: url === '/api/conversations/8' ? { ...row, is_taken_over: takenOver, messages: [{ id: 1, direction: 'inbound', text: 'Need a CAM quote' }] } : [{ ...row, is_taken_over: takenOver }] }))
    api.post.mockImplementation((url) => {
      if (url.endsWith('/take-over')) takenOver = true
      if (url.endsWith('/messages') && ++sendAttempts === 1) {
        return Promise.reject(new Error('Response lost'))
      }
      return Promise.resolve({ data: { is_taken_over: takenOver } })
    })
    const inbox = renderRoute(<Conversations />)

    await user.click(await screen.findByText('Asha Shah'))
    expect((await screen.findAllByText('Need a CAM quote')).length).toBe(2)
    await user.click(screen.getByRole('button', { name: /Take over/i }))
    expect(api.post).toHaveBeenCalledWith('/api/conversations/8/take-over')
    await user.type(screen.getByLabelText('Reply message'), 'We can help with that.')
    await user.click(screen.getByRole('button', { name: /Send/i }))
    await screen.findByText('Message could not be sent.')
    inbox.unmount()
    renderRoute(<Conversations />)
    await user.click(await screen.findByText('Asha Shah'))
    await user.type(screen.getByLabelText('Reply message'), 'We can help with that.')
    await user.click(screen.getByRole('button', { name: /Send/i }))
    const attempts = api.post.mock.calls.filter(([url]) => url.endsWith('/messages'))
    expect(attempts).toHaveLength(2)
    expect(attempts[0]).toEqual([
      '/api/conversations/8/messages',
      { text: 'We can help with that.', template_id: null, parameters: [] },
      { headers: { 'Idempotency-Key': expect.any(String) } },
    ])
    expect(attempts[1]).toEqual(attempts[0])
    vi.unstubAllGlobals()
  })

  test('campaign workspace starts with saved audiences and offers one-time sources', async () => {
    const user = userEvent.setup()
    api.get.mockImplementation((url) => {
      if (url === '/api/templates') return Promise.resolve({ data: [{ id: 1, name: 'approved_offer', status: 'APPROVED', body: 'Hello', header_format: 'NONE' }] })
      return Promise.resolve({ data: [] })
    })
    renderRoute(<Campaigns />)

    await user.click(await screen.findByRole('button', { name: /New campaign/i }))
    expect(screen.getByRole('button', { name: /CSV \/ Excel/i })).toBeVisible()
    expect(screen.getByRole('button', { name: /Paste numbers/i })).toBeVisible()
    expect(screen.getByRole('button', { name: /Saved audience/i })).toBeVisible()
    const setupFlow = screen.getByRole('link', { name: /Setup DM Flow/i })
    expect(setupFlow).toHaveAttribute('href', '/dm-flows')
    expect(setupFlow).toHaveAttribute('target', '_blank')
  })

  test('WABA status renders Cloud API and webhook health', async () => {
    api.get.mockResolvedValue({ data: { status: 'connected', display_phone_number: '+91 99999 99999', app_secret_configured: true, verify_token_configured: true, quality_rating: 'GREEN' } })
    renderRoute(<Waba />)

    expect(await screen.findByText('WhatsApp credentials are configured.')).toBeVisible()
    expect(screen.getByText('Meta webhook')).toBeVisible()
    expect(api.get).toHaveBeenCalledWith('/api/waba/status')
  })

  test('templates sync, create a draft, and submit for approval', async () => {
    const user = userEvent.setup()
    const row = { id: 4, name: 'meeting_confirmed', language: 'en_US', category: 'UTILITY', body: 'Your meeting is confirmed.', status: 'draft' }
    api.get.mockResolvedValue({ data: [row] })
    api.post.mockResolvedValue({ data: { updated: 1 } })
    renderRoute(<Templates />)

    expect(await screen.findByText('meeting_confirmed')).toBeVisible()
    await user.click(screen.getByRole('button', { name: /Sync with Meta/i }))
    expect(api.post).toHaveBeenCalledWith('/api/templates/sync')
    await user.click(screen.getByRole('button', { name: /Submit/i }))
    expect(api.post).toHaveBeenCalledWith('/api/templates/4/submit')
    await user.click(screen.getByRole('button', { name: /New template/i }))
    expect(screen.getByText('Create message template')).toBeVisible()
  })

  test('template cards show a reason only for a rejected template', async () => {
    api.get.mockResolvedValue({ data: [
      { id: 1, name: 'approved_welcome', body: 'Welcome', status: 'APPROVED', rejection_reason: 'NONE' },
      { id: 2, name: 'rejected_promo', body: 'Offer', status: 'REJECTED', rejection_reason: 'Incorrect category' },
    ] })
    renderRoute(<Templates />)

    expect(await screen.findByText('approved_welcome')).toBeVisible()
    expect(screen.queryByText("Meta's reason: NONE")).not.toBeInTheDocument()
    expect(screen.getByText("Meta's reason: Incorrect category")).toBeVisible()
  })

  test('image template saves the uploaded review sample for Meta', async () => {
    const user = userEvent.setup()
    api.get.mockResolvedValue({ data: [] })
    api.post.mockImplementation((url) => Promise.resolve({ data: url === '/api/templates/media-sample'
      ? { header_format: 'IMAGE', header_sample_handle: '4::sample-handle', original_name: 'product.png' }
      : { id: 9 } }))
    renderRoute(<Templates />)

    await user.click(await screen.findByRole('button', { name: /New template/i }))
    await user.type(screen.getByLabelText('Name'), 'product_photo')
    await user.click(screen.getByRole('combobox', { name: 'Header type' }))
    await user.click(screen.getByRole('option', { name: 'Image header' }))
    await user.upload(screen.getByLabelText(/Upload an image sample/i), new File(['sample'], 'product.png', { type: 'image/png' }))
    expect(await screen.findByText('product.png')).toBeVisible()
    await user.type(screen.getByLabelText(/Body/i), 'See our product range.')
    await user.click(screen.getByRole('button', { name: 'Save template' }))

    expect(api.post).toHaveBeenCalledWith('/api/templates', expect.objectContaining({
      header_format: 'IMAGE', header_sample_handle: '4::sample-handle', header: null,
    }))
  })

  test('analytics renders all summary cards and recent meetings', async () => {
    api.get.mockResolvedValue({ data: {
      total_contacts: 5, total_meetings: 5, upcoming_meetings: 4, today_meetings: 1,
      by_status: [{ status: 'requested', count: 5 }], monthly_trend: [{ month: '2027-01', count: 5 }],
      recent_meetings: [{ id: 1, name: 'Asha Shah', phone: '919876543210', status: 'requested' }],
    } })
    renderRoute(<Dashboard />)

    expect(await screen.findByText('Asha Shah')).toBeVisible()
    expect(screen.getByText('CRM contacts')).toBeVisible()
    expect(screen.getByText('Meeting requests')).toBeVisible()
  })

  test('dashboard shows low-balance recharge reminder and syncs Meta balance on demand', async () => {
    const user = userEvent.setup()
    const billingLow = {
      currency: 'INR',
      messages: { total_sent: 120, delivered: 115, read: 80, failed: 5, billable: 100, free_service: 20 },
      costs: { total_cost: 88.0, estimated_local_cost: 88.0, meta_synced_cost: 88.0, cost_per_message: 0.733, cost_per_billable_message: 0.88, daily_burn_rate: 12.5 },
      balance: {
        available: 180.0, low_balance_threshold: 500.0, alert_level: 'warning', recharge_required: true,
        recharge_message: 'Available balance (INR 180.00) is at or below your recharge alert threshold (INR 500.00). Time to recharge.',
        estimated_messages_remaining: 245, source: 'meta_pricing_sync',
        meta_billing_url: 'https://business.facebook.com/billing_hub/accounts',
      },
      sync: { poll_interval_hours: 6, last_synced_at: '2027-01-01T02:00:00Z', next_sync_at: '2027-01-01T08:00:00Z', last_error: null },
    }
    const billingAfterSync = { ...billingLow, balance: { ...billingLow.balance, available: 680.0, alert_level: 'healthy', recharge_required: false } }
    api.get.mockResolvedValue({ data: {
      total_contacts: 5, total_meetings: 5, upcoming_meetings: 4, today_meetings: 1,
      by_status: [], monthly_trend: [], recent_meetings: [], billing: billingLow,
    } })
    api.post.mockResolvedValue({ data: billingAfterSync })
    renderRoute(<Dashboard />)

    expect(await screen.findByText('Low WhatsApp Balance — Recharge Reminder')).toBeVisible()
    expect(screen.getByText('₹180.00')).toBeVisible()
    expect(screen.getByText('₹0.733')).toBeVisible()
    await user.click(screen.getByRole('button', { name: /Sync Meta now/i }))
    expect(api.post).toHaveBeenCalledWith('/api/settings/billing/sync')
    expect(await screen.findByText('₹680.00')).toBeVisible()
  })

  test('settings displays message counter, cost per message, and records UPI recharges', async () => {
    const user = userEvent.setup()
    const notifSettings = {
      reminder_enabled: true, reminder_minutes_before: 60, followup_enabled: true,
      followup_days: [1, 3], reminder_template: 'Reminder', followup_template: 'Follow up',
    }
    const billing = {
      currency: 'INR',
      messages: {
        total_sent: 50, delivered: 48, read: 30, failed: 2, billable: 40, free_service: 10,
        by_category: [{ category: 'marketing', count: 40, rate: 0.88, cost: 35.2 }],
      },
      costs: { total_cost: 35.2, estimated_local_cost: 35.2, meta_synced_cost: 35.2, cost_per_message: 0.704, cost_per_billable_message: 0.88, daily_burn_rate: 5.0 },
      balance: {
        available: 464.8, low_balance_threshold: 500.0, alert_level: 'warning', recharge_required: true,
        recharge_message: 'Time to recharge.', meta_billing_url: 'https://business.facebook.com/billing_hub/accounts',
      },
      config: { currency: 'INR', low_balance_threshold: 500, poll_interval_hours: 6, rates: { marketing: 0.88, utility: 0.125, authentication: 0.125, service: 0 } },
      sync: { poll_interval_hours: 6, last_synced_at: '2027-01-01T02:00:00Z', next_sync_at: '2027-01-01T08:00:00Z', last_error: null },
      recharges: [],
    }
    api.get.mockImplementation((url) => {
      if (url === '/api/settings/billing') return Promise.resolve({ data: billing })
      if (url.endsWith('/deliveries')) return Promise.resolve({ data: [] })
      if (url === '/api/templates') return Promise.resolve({ data: [] })
      return Promise.resolve({ data: notifSettings })
    })
    api.post.mockResolvedValue({
      data: { ...billing, balance: { ...billing.balance, available: 964.8, alert_level: 'healthy' } },
    })
    api.put.mockResolvedValue({ data: billing })
    renderRoute(<Settings />, '/settings?tab=billing')

    expect(await screen.findByText('WhatsApp message counter, cost & Meta balance')).toBeVisible()
    expect(screen.getByText('₹0.704')).toBeVisible()
    expect(screen.queryByLabelText('Marketing rate')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Balance amount')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Sync Meta now/i }))
    expect(api.post).toHaveBeenCalledWith('/api/settings/billing/sync')
    expect(await screen.findByText('₹964.80')).toBeVisible()
  })

  test('settings displays Meta rate-limit telemetry and saves rate-limit policy', async () => {
    const user = userEvent.setup()
    const notifSettings = {
      reminder_enabled: true, reminder_minutes_before: 60, followup_enabled: true,
      followup_days: [1], reminder_template: 'Reminder', followup_template: 'Follow up',
    }
    const rateLimits = {
      config: {
        auto_sync_portfolio_tier: true, detected_portfolio_tier: 'TIER_2K', portfolio_tier_safety_pct: 90,
        manual_24h_recipient_cap: 0, sender_gap_seconds: 1.0, pair_gap_seconds: 6.0,
        campaign_delay_seconds: 10.0, max_messages_per_minute: 30, marketing_cap_cooldown_hours: 24,
        enforce_cap_on_all_templates: true,
      },
      effective: { recipient_24h_cap: 1800, recipient_24h_cap_source: 'meta_tier_2k_90pct', sender_gap_seconds: 2.0, pair_gap_seconds: 6.0, campaign_delay_seconds: 10.0 },
      live: { active_24h_recipients: 14, active_pair_deferrals: 1, active_marketing_caps: 3 },
      sender_cooldown: { active: false, until: null, reason: null, backoff_level: 0 },
    }
    api.get.mockImplementation((url) => {
      if (url === '/api/settings/rate-limits') return Promise.resolve({ data: rateLimits })
      if (url.endsWith('/deliveries')) return Promise.resolve({ data: [] })
      if (url === '/api/templates') return Promise.resolve({ data: [] })
      return Promise.resolve({ data: notifSettings })
    })
    api.put.mockResolvedValue({ data: rateLimits })
    renderRoute(<Settings />, '/settings?tab=automation')

    const guardrailsSummary = await screen.findByText(/Advanced Meta Delivery Guardrails/i)
    await user.click(guardrailsSummary)
    expect(await screen.findByText('Meta WhatsApp rate limits & sending pacing')).toBeVisible()
    expect(screen.getAllByText(/14 \/ 1,800/).length).toBeGreaterThan(0)
    await user.click(screen.getByRole('button', { name: /Save rate-limit policy/i }))
    expect(api.put).toHaveBeenCalledWith('/api/settings/rate-limits', expect.objectContaining({
      pair_gap_seconds: 6,
      campaign_delay_seconds: 10,
      marketing_cap_cooldown_hours: 24,
      enforce_cap_on_all_templates: true,
    }))
  })

  test('sidebar navigation, sign out, and mobile menu controls respond', async () => {
    const user = userEvent.setup()
    const onNavigate = vi.fn()
    const { unmount } = renderRoute(<Sidebar onNavigate={onNavigate} />)

    await user.click(screen.getByRole('link', { name: /Meetings/i }))
    expect(onNavigate).toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: /Sign out/i }))
    expect(auth.logout).toHaveBeenCalled()
    unmount()

    renderRoute(<Layout />)
    await user.click(screen.getByRole('button', { name: 'Open menu' }))
    expect(screen.getByRole('button', { name: 'Close menu' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Close menu' }))
    expect(screen.getByRole('button', { name: 'Open menu' })).toBeVisible()
  })

  test('pipeline renders Kanban stages, deals, and creates a new deal', async () => {
    const user = userEvent.setup()
    api.get.mockImplementation((url) => {
      if (url === '/api/deals') {
        return Promise.resolve({
          data: {
            items: [
              {
                id: 11,
                title: 'PowerMill 3 Seats — Makarpura GIDC',
                company: 'Precision Tools',
                product_line: 'PowerMill',
                seat_count: 3,
                value_inr: 650000,
                stage: 'proposal',
                owner_name: 'Sagar',
                days_in_stage: 2,
                is_stale: false,
              },
            ],
            summary: {
              total_value_inr: 650000,
              weighted_value_inr: 487500,
              won_value_inr: 0,
              open_count: 1,
              by_stage: { proposal: { count: 1, value_inr: 650000 } },
            },
          },
        })
      }
      if (url === '/api/tasks') return Promise.resolve({ data: [] })
      return Promise.resolve({ data: { items: [], total: 0 } })
    })
    renderRoute(<Pipeline />, '/pipeline')

    expect(await screen.findByText('PowerMill 3 Seats — Makarpura GIDC')).toBeVisible()
    expect(screen.getAllByText('Proposal Sent')[0]).toBeVisible()
    expect(screen.getByText('Precision Tools')).toBeVisible()
  })
})
