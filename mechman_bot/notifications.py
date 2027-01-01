"""Async meeting reminder and follow-up scheduler."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .repository import CRMRepository
from .waba import WABAClient, WABAError

LOGGER = logging.getLogger(__name__)


class NotificationScheduler:
    def __init__(
        self, repository: CRMRepository, waba: WABAClient, interval_seconds: int = 30
    ) -> None:
        self.repository = repository
        self.waba = waba
        self.interval_seconds = interval_seconds
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._run(), name="meeting-notifications")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _send(
        self, meeting: dict, key: str, body: str, template_name: str = "",
        language: str = "en_US", mapping: list[str] | None = None, values: dict | None = None,
        *, now: datetime | None = None,
    ) -> bool:
        marketing = False
        parameters: list[str] = []
        if template_name:
            templates = await self.repository.list_templates()
            template = next((item for item in templates if item["name"] == template_name and item["language"] == language and item["status"] == "APPROVED"), None)
            if not template:
                raise RuntimeError("Selected reminder template is no longer approved")
            marketing = template.get("category") == "MARKETING"
            count = max([int(value) for value in re.findall(r"\{\{(\d+)\}\}", template["body"])], default=0)
            mapping = mapping if mapping is not None else ["name"]
            if len(mapping) != count:
                raise RuntimeError("Template variable mapping does not match the approved message")
            available = {"name": meeting["name"], **(values or {})}
            parameters = [str(available.get(key, "")) for key in mapping]
            if any(not value for value in parameters):
                raise RuntimeError("A template variable has no value")
            body = template["body"]
            for index, value in enumerate(parameters, 1):
                body = body.replace(f"{{{{{index}}}}}", value)
        else:
            conversation_id = meeting.get("conversation_id")
            if not conversation_id or not await self.repository.within_service_window(
                int(conversation_id)
            ):
                raise RuntimeError(
                    "An approved Meta template is required outside the 24-hour service window"
                )
        delivery_id = None

        async def reserve() -> bool:
            nonlocal delivery_id
            delivery_id = await self.repository.claim_notification_delivery(
                meeting, key, body, now or datetime.now(UTC), marketing=marketing
            )
            return delivery_id is not None

        try:
            if template_name:
                wa_id = await self.waba.send_template(
                    meeting["phone"],
                    template_name,
                    language,
                    parameters,
                    before_send=reserve,
                    template_category="MARKETING" if marketing else "UTILITY",
                    business_initiated=True,
                )
            else:
                wa_id = await self.waba.send_text(meeting["phone"], body, before_send=reserve)
            if delivery_id is None:
                return False
            if not wa_id:
                raise WABAError("Meta returned no message ID", outcome_unknown=True)
        except WABAError as exc:
            if delivery_id is not None:
                await self.repository.finish_notification_delivery(
                    delivery_id, "uncertain" if exc.outcome_unknown else "failed", error=str(exc)[:2000]
                )
            raise
        except (Exception, asyncio.CancelledError):
            if delivery_id is not None:
                await asyncio.shield(
                    self.repository.finish_notification_delivery(
                        delivery_id, "uncertain", error="Send result was not recorded. Verify delivery before retrying."
                    )
                )
            raise
        await self.repository.finish_notification_delivery(delivery_id, "accepted", wa_message_id=wa_id)
        if hasattr(self.repository, "record_outbound_billing_event"):
            await self.repository.record_outbound_billing_event(
                wa_id,
                source="notification",
                category=("marketing" if marketing else "utility") if template_name else "service",
                billable=None if template_name else False,
                status="accepted",
            )
        if meeting.get("conversation_id"):
            await self.repository.add_message(
                meeting["conversation_id"],
                direction="outbound",
                body=body,
                sender="scheduler",
                wa_message_id=wa_id,
                message_type="template" if template_name else "text",
                status="accepted",
            )
        return True

    async def run_once(self, now: datetime | None = None) -> int:
        if not self.waba.configured:
            return 0
        now = now or datetime.now(UTC)
        await self.repository.recover_notification_deliveries()
        await self.repository.prune_early_message_receipts()
        settings = await self.repository.notification_settings()
        jobs = []
        if settings.get("reminder_enabled"):
            minutes = int(settings.get("reminder_minutes_before", 60))
            jobs.append(("reminder", now, now + timedelta(minutes=minutes), minutes, ""))
        if settings.get("followup_enabled"):
            for days in sorted(set(settings.get("followup_days", [1, 3]))):
                due = now - timedelta(days=int(days))
                jobs.append((f"followup:{days}", due - timedelta(days=1), due, "", days))

        sent = 0
        for key, begins, ends, minutes, days in jobs:
            prefix = key.split(":", 1)[0]
            candidates = await self.repository.notification_candidates(key, begins, ends)
            for meeting in candidates:
                message = str(settings.get(f"{prefix}_template", ""))
                try:
                    start = meeting["start_at"].astimezone(ZoneInfo("Asia/Kolkata"))
                    values = {
                        "name": meeting["name"], "date": start.strftime("%d %B %Y"),
                        "time": start.strftime("%I:%M %p"), "minutes": minutes, "days": days,
                    }
                    sent += await self._send(
                        meeting, key, message.format(**values),
                        str(settings.get(f"{prefix}_meta_template", "")),
                        str(settings.get(f"{prefix}_meta_language", "en_US")),
                        settings.get(f"{prefix}_meta_parameters", ["name"]), values, now=now,
                    )
                except (ValueError, RuntimeError) as exc:
                    LOGGER.warning("Meeting notification failed for %s", meeting["id"])
                    await self.repository.record_notification_failure(
                        meeting, f"{key}@{meeting['slot_revision']}", message, str(exc)
                    )
        return sent

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                LOGGER.exception("Notification scheduler cycle failed")
            await asyncio.sleep(self.interval_seconds)
