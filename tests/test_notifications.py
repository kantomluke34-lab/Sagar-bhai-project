from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, AsyncMock

import pytest

from mechman_bot.notifications import NotificationScheduler


def meeting() -> dict:
    return {
        "id": 7,
        "conversation_id": 3,
        "phone": "919999999999",
        "name": "Kunj",
    }


@pytest.mark.asyncio
async def test_free_text_is_blocked_outside_service_window() -> None:
    repository = AsyncMock()
    repository.list_templates.return_value = [{"name": "meeting_reminder", "language": "en_US", "status": "APPROVED", "body": "Hello {{1}}"}]
    repository.within_service_window.return_value = False
    waba = AsyncMock()
    scheduler = NotificationScheduler(repository, waba)

    with pytest.raises(RuntimeError, match="approved Meta template"):
        await scheduler._send(meeting(), "reminder", "Your meeting starts soon")

    waba.send_text.assert_not_awaited()
    repository.claim_notification_delivery.assert_not_awaited()


@pytest.mark.asyncio
async def test_approved_template_can_send_outside_service_window() -> None:
    repository = AsyncMock()
    repository.claim_notification_delivery.return_value = 12
    repository.list_templates.return_value = [{"name": "meeting_reminder", "language": "en_US", "status": "APPROVED", "body": "Hello {{1}}"}]
    waba = AsyncMock()
    async def provider(*args, before_send, **_kwargs):
        assert await before_send()
        return "wamid.1"

    waba.send_template.side_effect = provider
    scheduler = NotificationScheduler(repository, waba)

    await scheduler._send(
        meeting(),
        "reminder",
        "Your meeting starts soon",
        "meeting_reminder",
    )

    waba.send_template.assert_awaited_once_with(
        "919999999999",
        "meeting_reminder",
        "en_US",
        ["Kunj"],
        before_send=ANY,
        template_category="UTILITY",
        business_initiated=True,
    )
    repository.finish_notification_delivery.assert_awaited_once_with(
        12, "accepted", wa_message_id="wamid.1"
    )


@pytest.mark.asyncio
async def test_notification_tick_catches_up_overdue_reminders_and_completed_followups() -> None:
    repository = AsyncMock()
    repository.notification_settings.return_value = {
        "reminder_enabled": True, "reminder_minutes_before": 60,
        "followup_enabled": True, "followup_days": [1],
    }
    repository.notification_candidates.return_value = []
    scheduler = NotificationScheduler(repository, AsyncMock(configured=True))
    now = datetime(2026, 12, 31, 6, tzinfo=UTC)
    assert await scheduler.run_once(now) == 0
    assert [call.args for call in repository.notification_candidates.await_args_list] == [
        ("reminder", now, now + timedelta(hours=1)),
        ("followup:1", now - timedelta(days=2), now - timedelta(days=1)),
    ]
