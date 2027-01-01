"""Database operations used by the API, WABA webhook, and scheduler."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from .billing import BillingRepository
from .bot_reply_repository import BotReplyRepository
from .campaign_repository import CampaignRepository
from .coexistence_repository import CoexistenceRepository
from .crm_deals_repository import CRMDealsRepository
from .database import (
    AppSetting,
    BotReplyJob,
    Campaign,
    CampaignDelivery,
    CampaignRun,
    Contact,
    ContactConsent,
    Conversation,
    Database,
    EarlyMessageReceipt,
    ManualMessageSend,
    MediaAsset,
    Meeting,
    MeetingHistory,
    Message,
    MessageTemplate,
    NotificationDelivery,
    RecipientList,
    RecipientListMember,
    User,
    WhatsAppMarketingStop,
    as_dict,
)
from .delivery_state import (
    OUTBOUND_STATUS_RANK,
    RETRY_BACKOFF_MINUTES,
    THROTTLE_SETTING,
    cooldown_until,
    lock_message_receipt,
    phone_aliases,
    receipt_advances,
)
from .dm_flow_repository import DMFlowRepository
from .inbox_queries import InboxQueries
from .rate_limits import (
    DEFAULT_RATE_LIMIT_SETTINGS,
    RATE_LIMIT_SETTINGS_KEY,
    normalize_portfolio_tier,
)
from .waba import SENDER_THROTTLE_CODES

DEFAULT_NOTIFICATION_SETTINGS = {
    "reminder_enabled": True,
    "reminder_minutes_before": 60,
    "followup_enabled": True,
    "followup_days": [1, 3],
    "reminder_template": (
        "Hi {name}, a quick reminder from Mechman Solutions — your meeting is "
        "scheduled for {date} at {time} IST. See you in about {minutes} minutes."
    ),
    "followup_template": (
        "Hi {name}, following up {days} day(s) after our Mechman Solutions meeting "
        "on {date}. Is there anything you would like us to clarify?"
    ),
}


class CRMRepository(
    CampaignRepository,
    InboxQueries,
    DMFlowRepository,
    BotReplyRepository,
    BillingRepository,
    CoexistenceRepository,
    CRMDealsRepository,
):
    def __init__(self, database: Database) -> None:
        self.database = database

    async def seed(self, username: str, password_hash: str) -> None:
        async with self.database.session_factory() as session:
            user = await session.scalar(
                select(User).where(func.lower(User.username) == username.lower())
            )
            if user is None:
                await session.execute(
                    pg_insert(User)
                    .values(username=username, full_name="Mechman Admin", password_hash=password_hash)
                    .on_conflict_do_nothing(index_elements=[User.username])
                )
            await session.execute(
                pg_insert(AppSetting)
                .values(key="notifications", value=DEFAULT_NOTIFICATION_SETTINGS)
                .on_conflict_do_nothing(index_elements=[AppSetting.key])
            )
            await session.commit()

    async def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.scalar(
                select(User).where(func.lower(User.username) == username.lower())
            )
            return as_dict(row) if row else None

    async def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(User, user_id)
            return as_dict(row) if row else None

    async def update_user_password(self, user_id: int, password_hash: str) -> int | bool:
        async with self.database.session_factory() as session:
            row = await session.get(User, user_id)
            if not row:
                return False
            row.password_hash = password_hash
            row.token_version = int(row.token_version or 1) + 1
            new_version = row.token_version
            await session.commit()
            return new_version

    async def upsert_conversation(
        self, phone: str, display_name: str = "", source: str = "whatsapp"
    ) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            await lock_message_receipt(session, f"conversation:{phone}")
            contact_query = (
                select(Contact)
                .where(Contact.phone.in_(phone_aliases(phone)))
                .order_by((Contact.phone == phone).desc(), Contact.id)
                .limit(1)
            )
            contact = await session.scalar(contact_query)
            if contact is None:
                await session.execute(
                    pg_insert(Contact)
                    .values(name=display_name or "WhatsApp contact", phone=phone, source=source)
                    .on_conflict_do_nothing(index_elements=[Contact.phone])
                )
                contact = (await session.scalars(contact_query)).one()
            if display_name and contact.name in {"", "WhatsApp contact"}:
                contact.name = display_name
            conversation = await session.scalar(
                select(Conversation).where(Conversation.contact_id == contact.id)
            )
            if conversation is None:
                conversation = Conversation(
                    contact_id=contact.id,
                    phone=phone,
                    display_name=display_name or contact.name,
                    bot_state={"stage": "welcome"},
                )
                session.add(conversation)
                await session.flush()
            elif display_name:
                conversation.display_name = display_name
            await session.commit()
            await session.refresh(conversation)
            result = as_dict(conversation)
            result["contact_name"] = contact.name
            return result

    async def get_conversation(self, conversation_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            conversation = await session.scalar(
                select(Conversation)
                .options(selectinload(Conversation.contact))
                .where(Conversation.id == conversation_id)
            )
            if not conversation:
                return None
            result = as_dict(conversation)
            result["contact_name"] = conversation.contact.name
            result["contact"] = as_dict(conversation.contact)
            return result

    async def get_conversation_by_phone(self, phone: str) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            conversation = await session.scalar(
                select(Conversation).where(Conversation.phone == phone)
            )
            return as_dict(conversation) if conversation else None

    async def set_takeover(self, conversation_id: int, taken_over: bool) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            conversation = await session.get(Conversation, conversation_id)
            if not conversation:
                return None
            conversation.is_taken_over = taken_over
            conversation.taken_over_at = datetime.now(UTC) if taken_over else None
            await session.commit()
            await session.refresh(conversation)
            return as_dict(conversation)

    async def add_message(
        self,
        conversation_id: int,
        *,
        direction: str,
        body: str,
        sender: str,
        wa_message_id: str | None = None,
        message_type: str = "text",
        status: str = "received",
        metadata: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
        manual_send_key: str | None = None,
        queue_bot_reply: bool = False,
        bot_state: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            if direction == "outbound" and wa_message_id:
                await lock_message_receipt(session, wa_message_id)
                receipt = await session.get(EarlyMessageReceipt, wa_message_id)
                if receipt and receipt_advances(status, receipt.status):
                    status = receipt.status
                    if receipt.error:
                        metadata = {**(metadata or {}), "error": receipt.error}
            message = Message(
                conversation_id=conversation_id,
                direction=direction,
                body=body,
                sender=sender,
                wa_message_id=wa_message_id or None,
                message_type=message_type,
                status=status,
                metadata_json=metadata or {},
                occurred_at=occurred_at or datetime.now(UTC),
            )
            session.add(message)
            try:
                if queue_bot_reply:
                    # Sequence inbox emissions by the order they acquire this thread lock.
                    await session.scalar(
                        select(Conversation.id).where(Conversation.id == conversation_id)
                        .with_for_update().execution_options(autoflush=False)
                    )
                    await session.flush()
                    session.add(BotReplyJob(message_id=message.id, conversation_id=conversation_id))
                conversation_updates: dict[str, Any] = {
                    "last_message_at": func.greatest(Conversation.last_message_at, message.occurred_at),
                }
                if bot_state is not None:
                    conversation_updates["bot_state"] = bot_state
                    if bot_state.get("language"):
                        conversation_updates["language"] = str(bot_state["language"])
                await session.execute(
                    update(Conversation)
                    .where(Conversation.id == conversation_id)
                    .values(**conversation_updates)
                )
                if manual_send_key:
                    await session.execute(
                        update(ManualMessageSend)
                        .where(
                            ManualMessageSend.conversation_id == conversation_id,
                            ManualMessageSend.idempotency_key == manual_send_key,
                            ManualMessageSend.status == "sending",
                        )
                        .values(status="accepted", wa_message_id=wa_message_id)
                    )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return None
            await session.refresh(message)
            return as_dict(message)

    async def within_service_window(self, conversation_id: int) -> bool:
        async with self.database.session_factory() as session:
            last_inbound = await session.scalar(
                select(func.max(Message.occurred_at)).where(
                    Message.conversation_id == conversation_id,
                    Message.direction == "inbound",
                )
            )
            return bool(last_inbound and last_inbound >= datetime.now(UTC) - timedelta(hours=24))

    async def get_service_window_status(self, conversation_id: int) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            last_inbound = await session.scalar(
                select(func.max(Message.occurred_at)).where(
                    Message.conversation_id == conversation_id,
                    Message.direction == "inbound",
                )
            )
        if last_inbound is None:
            return {
                "open": False,
                "last_inbound_at": None,
                "expires_at": None,
                "remaining_seconds": 0,
            }
        if last_inbound.tzinfo is None:
            last_inbound = last_inbound.replace(tzinfo=UTC)
        expires_at = last_inbound + timedelta(hours=24)
        remaining_seconds = max(0, int((expires_at - datetime.now(UTC)).total_seconds()))
        return {
            "open": remaining_seconds > 0,
            "last_inbound_at": last_inbound,
            "expires_at": expires_at,
            "remaining_seconds": remaining_seconds,
        }

    async def last_outbound_message_at(self, conversation_id: int) -> datetime | None:
        async with self.database.session_factory() as session:
            ts = await session.scalar(
                select(func.max(Message.occurred_at)).where(
                    Message.conversation_id == conversation_id,
                    Message.direction == "outbound",
                )
            )
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return ts

    async def count_recent_automated_replies(
        self, conversation_id: int, *, window_minutes: int = 60
    ) -> int:
        cutoff = datetime.now(UTC) - timedelta(minutes=max(1, window_minutes))
        async with self.database.session_factory() as session:
            count = await session.scalar(
                select(func.count(Message.id)).where(
                    Message.conversation_id == conversation_id,
                    Message.direction == "outbound",
                    Message.sender.in_(("bot", "dm_flow")),
                    Message.occurred_at >= cutoff,
                )
            )
        return int(count or 0)

    async def count_inbound_messages(self, conversation_id: int) -> int:
        async with self.database.session_factory() as session:
            count = await session.scalar(
                select(func.count(Message.id)).where(
                    Message.conversation_id == conversation_id,
                    Message.direction == "inbound",
                )
            )
        return int(count or 0)

    async def has_prior_inbound_message(
        self, conversation_id: int, before_message_id: int
    ) -> bool:
        async with self.database.session_factory() as session:
            prior = await session.scalar(
                select(Message.id)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.direction == "inbound",
                    Message.id < before_message_id,
                )
                .limit(1)
            )
        return prior is not None

    async def get_manual_message_send(self, conversation_id: int, key: str) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(ManualMessageSend, (conversation_id, key))
            return as_dict(row) if row else None

    async def claim_manual_message_send(self, conversation_id: int, key: str, request_hash: str) -> bool:
        async with self.database.session_factory() as session:
            statement = pg_insert(ManualMessageSend).values(
                conversation_id=conversation_id,
                idempotency_key=key,
                request_hash=request_hash,
                status="sending",
            )
            statement = statement.on_conflict_do_update(
                index_elements=["conversation_id", "idempotency_key"],
                set_={"status": "sending"},
                where=and_(
                    ManualMessageSend.request_hash == request_hash,
                    ManualMessageSend.status == "failed",
                ),
            ).returning(ManualMessageSend.idempotency_key)
            claimed = await session.scalar(statement)
            await session.commit()
            return claimed is not None

    async def finish_manual_message_send(
        self, conversation_id: int, key: str, status: str, wa_message_id: str | None = None
    ) -> None:
        async with self.database.session_factory() as session:
            await session.execute(
                update(ManualMessageSend)
                .where(
                    ManualMessageSend.conversation_id == conversation_id,
                    ManualMessageSend.idempotency_key == key,
                    ManualMessageSend.status == "sending",
                )
                .values(status=status, wa_message_id=wa_message_id)
            )
            await session.commit()

    async def update_message_status(
        self,
        wa_message_id: str,
        status: str,
        error: str | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
        *,
        campaign_delivery_id: int | None = None,
        pricing: dict[str, Any] | None = None,
    ) -> None:
        if not wa_message_id or len(wa_message_id) > 200:
            return
        if status not in OUTBOUND_STATUS_RANK and status != "failed":
            return
        sender_limited = status == "failed" and (
            error_code in SENDER_THROTTLE_CODES
            or (error_code is None and "too many messages sent from this phone number" in (error or "").lower())
        )

        async with self.database.session_factory() as session:
            await lock_message_receipt(session, wa_message_id)
            now = datetime.now(UTC)
            row = await session.scalar(
                select(Message).where(Message.wa_message_id == wa_message_id, Message.direction == "outbound")
            )
            message_changed = row is not None and receipt_advances(row.status, status)
            if message_changed and row:
                row.status = status
                metadata = dict(row.metadata_json or {})
                if status == "failed" and error:
                    metadata["error"] = error[:2000]
                elif status in {"delivered", "read"}:
                    metadata.pop("error", None)
                row.metadata_json = metadata
            notification = await session.scalar(
                select(NotificationDelivery).where(NotificationDelivery.wa_message_id == wa_message_id)
            )
            notification_changed = notification is not None and receipt_advances(notification.status, status)
            if notification_changed and notification:
                notification.status = status
                notification.error = (error or "Meta reported delivery failure")[:2000] if status == "failed" else None
            delivery = await session.scalar(
                select(CampaignDelivery)
                .where(CampaignDelivery.wa_message_id == wa_message_id)
            )
            if delivery is None and campaign_delivery_id is not None:
                # Meta can report a status before the send response reaches the worker.
                candidate = await session.get(CampaignDelivery, campaign_delivery_id)
                if candidate and (
                    candidate.wa_message_id == wa_message_id
                    or (
                        candidate.wa_message_id is None
                        and candidate.status in {"pending", "sending", "uncertain"}
                    )
                ):
                    delivery = candidate
            run = await session.get(CampaignRun, delivery.run_id) if delivery else None
            campaign = None
            if run and delivery:
                # Campaign update paths acquire the campaign lock before the delivery lock.
                campaign = await session.get(Campaign, run.campaign_id, with_for_update=True)
                await session.refresh(run)
                delivery = await session.get(
                    CampaignDelivery, delivery.id, with_for_update=True, populate_existing=True
                )
                if delivery and (
                    delivery.wa_message_id not in {None, wa_message_id}
                    or (delivery.wa_message_id is None and delivery.status == "skipped")
                ):
                    delivery = None
            delivery_changed = delivery is not None and receipt_advances(delivery.status, status)
            if delivery_changed and delivery:
                delivery.wa_message_id = wa_message_id
                delivery.accepted_at = delivery.accepted_at or now
                delivery.status = status
                delivery.meta_error_code = error_code
                delivery.meta_error_subcode = error_subcode
                if status == "delivered":
                    delivery.delivered_at = now
                elif status == "read":
                    delivery.read_at = now
                elif status == "failed":
                    delivery.error = error or "Meta reported delivery failure"
                if status in {"delivered", "read"}:
                    delivery.error = None
                if run and campaign:
                    campaign.updated_at = now
                    await self._refresh_campaign_counts(session, run.campaign_id)
                    await self._reconcile_finished_run(session, run)
            receipt_changed = False
            if row is None and delivery is None:
                receipt = await session.get(EarlyMessageReceipt, wa_message_id)
                if receipt is None:
                    receipt = EarlyMessageReceipt(wa_message_id=wa_message_id, status=status)
                    session.add(receipt)
                    receipt_changed = True
                elif receipt_advances(receipt.status, status):
                    receipt.status = status
                    receipt_changed = True
                if receipt_changed:
                    receipt.error = (error or "Meta reported delivery failure")[:2000] if status == "failed" else None
                    receipt.meta_error_code = error_code
                    receipt.meta_error_subcode = error_subcode
                    receipt.received_at = now
            if sender_limited and (message_changed or delivery_changed or notification_changed or receipt_changed):
                await self._set_waba_throttle(
                    session,
                    error or "Meta temporarily limited this sender",
                    now=now,
                )
            is_mobile_app_echo = row is not None and row.sender == "mobile_app"
            await session.commit()
        if not is_mobile_app_echo:
            pricing_data = pricing if isinstance(pricing, dict) else {}
            billable_raw = pricing_data.get("billable")
            billable = bool(billable_raw) if isinstance(billable_raw, bool) else None
            pricing_type = str(pricing_data.get("type") or "").upper()
            if pricing_type in {"FREE_CUSTOMER_SERVICE", "FREE_ENTRY_POINT"}:
                billable = False
            await self.record_outbound_billing_event(
                wa_message_id,
                source="webhook",
                category=str(pricing_data.get("category") or "") or None,
                status=status,
                billable=billable,
                pricing_model=str(pricing_data.get("pricing_model") or "") or None,
                meta_error_code=error_code,
            )
        if status == "failed" and error_code == 131042:
            await self.record_payment_blocked(
                error or "Meta rejected a message due to insufficient prepaid balance (131042)."
            )

    async def prune_early_message_receipts(self) -> None:
        async with self.database.session_factory() as session:
            expired = (
                select(EarlyMessageReceipt.wa_message_id)
                .where(EarlyMessageReceipt.received_at < datetime.now(UTC) - timedelta(days=7))
                .order_by(EarlyMessageReceipt.received_at)
                .limit(500)
                .with_for_update(skip_locked=True)
            )
            await session.execute(
                delete(EarlyMessageReceipt).where(EarlyMessageReceipt.wa_message_id.in_(expired))
            )
            await session.commit()

    async def _set_waba_throttle(
        self, session: Any, reason: str, *, now: datetime, retry_after: int = 0
    ) -> None:
        await session.execute(
            pg_insert(AppSetting).values(key=THROTTLE_SETTING, value={}).on_conflict_do_nothing()
        )
        setting = await session.get(AppSetting, THROTTLE_SETTING, with_for_update=True)
        until = cooldown_until(setting)
        level = setting.value.get("level", 0)
        if not isinstance(level, int):
            level = 0
        level = min(max(level, 0), len(RETRY_BACKOFF_MINUTES) - 1)
        provider_until = now + timedelta(seconds=retry_after)
        if until and until > now:
            # Webhooks from one batch share its cooldown instead of each doubling it.
            until = max(until, provider_until)
        else:
            level = min(level + 1, len(RETRY_BACKOFF_MINUTES) - 1) if (
                until and now - until < timedelta(hours=24)
            ) else 0
            until = max(now + timedelta(minutes=RETRY_BACKOFF_MINUTES[level]), provider_until)
        setting.value = {"until": until.isoformat(), "reason": reason[:500], "level": level}

    async def trip_waba_throttle(self, reason: str, retry_after: int = 0) -> None:
        async with self.database.session_factory() as session:
            await self._set_waba_throttle(
                session, reason, now=datetime.now(UTC), retry_after=retry_after
            )
            await session.commit()

    async def waba_throttled(self) -> bool:
        async with self.database.session_factory() as session:
            until = cooldown_until(await session.get(AppSetting, THROTTLE_SETTING))
            return until is not None and until > datetime.now(UTC)

    async def waba_throttle_status(self) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            setting = await session.get(AppSetting, THROTTLE_SETTING)
            until = cooldown_until(setting)
            now = datetime.now(UTC)
            active = until is not None and until > now
            return {
                "active": active,
                "until": until.isoformat() if active and until else None,
                "reason": str((setting.value or {}).get("reason") or "") if active and setting else None,
                "backoff_level": int((setting.value or {}).get("level") or 0) if active and setting else 0,
            }

    async def get_rate_limit_settings(self) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, RATE_LIMIT_SETTINGS_KEY)
            stored = dict(row.value) if row and isinstance(row.value, dict) else {}
        return {**DEFAULT_RATE_LIMIT_SETTINGS, **stored}

    async def save_rate_limit_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        current = await self.get_rate_limit_settings()
        merged = {**current, **values}
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, RATE_LIMIT_SETTINGS_KEY)
            if row is None:
                session.add(AppSetting(key=RATE_LIMIT_SETTINGS_KEY, value=merged))
            else:
                row.value = merged
            await session.commit()
        return merged

    async def record_detected_portfolio_tier(self, tier: str) -> None:
        normalized = normalize_portfolio_tier(tier)
        if not normalized:
            return
        await self.save_rate_limit_settings({"detected_portfolio_tier": normalized})

    async def create_meeting(
        self, data: dict[str, Any], changed_by: str = "booking_form"
    ) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            # Serialize calendar writes so simultaneous requests cannot claim the same slot.
            await session.execute(select(func.pg_advisory_xact_lock(1296384835)))
            if data.get("status", "requested") in {"requested", "confirmed", "scheduled"}:
                conflict = await session.scalar(
                    select(Meeting.id)
                    .where(
                        Meeting.status.in_(["requested", "confirmed", "scheduled"]),
                        Meeting.start_at < data["end_at"],
                        Meeting.end_at > data["start_at"],
                    )
                    .limit(1)
                )
                if conflict is not None:
                    raise ValueError("That slot is no longer available")
            matches = (
                await session.scalars(
                    select(Contact).where(Contact.phone.in_(phone_aliases(data["phone"])))
                )
            ).all()
            contact = next(
                (item for item in matches if item.phone == data["phone"]),
                matches[0] if matches else None,
            )
            company_value = str(data.get("company") or "").strip()
            city_value = str(data.get("city") or "").strip()
            if contact is None:
                contact = Contact(
                    name=data["name"],
                    phone=data["phone"],
                    email=data.get("email"),
                    company=company_value or None,
                    city=city_value or None,
                    source=data.get("source", "web_form"),
                    lead_stage=data.get("lead_stage") or "new",
                )
                session.add(contact)
                await session.flush()
            elif data.get("source", "web_form") != "web_form":
                contact.name = data["name"] or contact.name
                contact.email = data.get("email") or contact.email
                if company_value:
                    contact.company = company_value
                if city_value:
                    contact.city = city_value
            else:
                if not contact.company and company_value:
                    contact.company = company_value
                if not contact.city and city_value:
                    contact.city = city_value
            conversation = await session.scalar(
                select(Conversation).where(Conversation.contact_id == contact.id)
            )
            meeting_columns = {column.key for column in Meeting.__table__.columns}
            meeting = Meeting(
                contact_id=contact.id,
                conversation_id=conversation.id if conversation else None,
                lead_stage=contact.lead_stage,
                **{
                    key: value
                    for key, value in data.items()
                    if key in meeting_columns
                    and key not in {"contact_id", "conversation_id", "lead_stage"}
                },
            )
            session.add(meeting)
            await session.flush()
            session.add(
                MeetingHistory(
                    meeting_id=meeting.id,
                    action="meeting_created",
                    new_value=meeting.status,
                    changed_by=changed_by,
                )
            )
            await session.commit()
            await session.refresh(meeting)
            return as_dict(meeting)

    async def busy_ranges(self, begins: datetime, ends: datetime) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (
                await session.scalars(
                    select(Meeting).where(
                        Meeting.status.in_(["requested", "confirmed", "scheduled"]),
                        Meeting.start_at < ends,
                        Meeting.end_at > begins,
                    )
                )
            ).all()
            return [as_dict(row) for row in rows]

    async def list_meetings(
        self, query: str = "", status: str = "", date_from: str = "", date_to: str = ""
    ) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            statement = select(Meeting).order_by(Meeting.start_at.desc())
            if query:
                pattern = f"%{query}%"
                statement = statement.where(
                    or_(
                        Meeting.name.ilike(pattern),
                        Meeting.phone.ilike(pattern),
                        Meeting.company.ilike(pattern),
                        Meeting.interest.ilike(pattern),
                        Meeting.purpose.ilike(pattern),
                    )
                )
            if status:
                statement = statement.where(Meeting.status == status)
            if date_from:
                try:
                    statement = statement.where(Meeting.start_at >= datetime.fromisoformat(date_from))
                except ValueError as exc:
                    raise ValueError("Invalid date_from format; use ISO-8601 (YYYY-MM-DD)") from exc
            if date_to:
                try:
                    statement = statement.where(
                        Meeting.start_at < datetime.fromisoformat(date_to) + timedelta(days=1)
                    )
                except ValueError as exc:
                    raise ValueError("Invalid date_to format; use ISO-8601 (YYYY-MM-DD)") from exc
            rows = (await session.scalars(statement)).all()
            return [as_dict(row) for row in rows]

    async def get_meeting(self, meeting_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            meeting = await session.get(Meeting, meeting_id)
            if not meeting:
                return None
            result = as_dict(meeting)
            result["contact_lead_stage"] = await session.scalar(
                select(Contact.lead_stage).where(Contact.id == meeting.contact_id)
            )
            history = (
                await session.scalars(
                    select(MeetingHistory)
                    .where(MeetingHistory.meeting_id == meeting_id)
                    .order_by(MeetingHistory.created_at.desc())
                )
            ).all()
            result["history"] = [as_dict(row) for row in history]
            return result

    async def update_meeting(
        self, meeting_id: int, values: dict[str, Any], changed_by: str
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            await session.execute(select(func.pg_advisory_xact_lock(1296384835)))
            meeting = await session.get(Meeting, meeting_id)
            if not meeting:
                return None
            start = values.get("start_at", meeting.start_at)
            end = values.get("end_at", meeting.end_at)
            status = values.get("status", meeting.status)
            if start.tzinfo is None or end.tzinfo is None or end <= start:
                raise ValueError("Choose a valid start and end time with a timezone")
            if status in {"requested", "confirmed", "scheduled"}:
                conflict = await session.scalar(
                    select(Meeting.id)
                    .where(
                        Meeting.id != meeting_id,
                        Meeting.status.in_(["requested", "confirmed", "scheduled"]),
                        Meeting.start_at < end,
                        Meeting.end_at > start,
                    )
                    .limit(1)
                )
                if conflict is not None:
                    raise ValueError("That slot is no longer available")
            changes = dict(values)
            expected_stage = changes.pop("expected_contact_lead_stage", None)
            next_stage = changes.get("lead_stage")
            if next_stage is not None and (
                expected_stage is not None or next_stage != meeting.lead_stage
            ):
                contact = await session.get(Contact, meeting.contact_id, with_for_update=True)
                if contact:
                    if expected_stage is not None and contact.lead_stage != expected_stage:
                        raise ValueError("The CRM stage changed. Reopen the meeting before updating it.")
                    contact.lead_stage = next_stage
            for key, value in changes.items():
                if not hasattr(meeting, key):
                    continue
                old = getattr(meeting, key)
                if old != value:
                    setattr(meeting, key, value)
                    session.add(
                        MeetingHistory(
                            meeting_id=meeting.id,
                            action=f"{key}_changed",
                            old_value=str(old) if old is not None else None,
                            new_value=str(value) if value is not None else None,
                            changed_by=changed_by,
                        )
                    )
            await session.commit()
        return await self.get_meeting(meeting_id)

    async def list_contacts(
        self,
        query: str = "",
        page: int | None = None,
        page_size: int = 50,
        consent_status: str | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        async with self.database.session_factory() as session:
            activity = (
                select(
                    Meeting.contact_id.label("contact_id"),
                    func.count(Meeting.id).label("meeting_count"),
                    func.max(Meeting.updated_at).label("last_activity"),
                    func.min(
                        case(
                            (
                                and_(
                                    Meeting.start_at >= datetime.now(UTC),
                                    Meeting.status.in_(["requested", "confirmed", "scheduled"]),
                                ),
                                Meeting.start_at,
                            )
                        )
                    ).label("next_meeting"),
                )
                .group_by(Meeting.contact_id)
                .subquery()
            )
            statement = (
                select(
                    Contact,
                    ContactConsent,
                    activity.c.meeting_count,
                    activity.c.last_activity,
                    activity.c.next_meeting,
                )
                .outerjoin(ContactConsent, ContactConsent.contact_id == Contact.id)
                .outerjoin(activity, activity.c.contact_id == Contact.id)
                .order_by(Contact.updated_at.desc(), Contact.id.desc())
            )
            count_statement = select(func.count(Contact.id))
            if consent_status:
                statement = statement.where(ContactConsent.status == consent_status, ~self._marketing_stopped())
                count_statement = count_statement.join(
                    ContactConsent, ContactConsent.contact_id == Contact.id
                ).where(ContactConsent.status == consent_status, ~self._marketing_stopped())
            if query:
                pattern = f"%{query}%"
                condition = or_(
                    Contact.name.ilike(pattern),
                    Contact.phone.ilike(pattern),
                    Contact.company.ilike(pattern),
                    Contact.email.ilike(pattern),
                )
                statement = statement.where(condition)
                count_statement = count_statement.where(condition)
            total = await session.scalar(count_statement) if page is not None else None
            if page is not None:
                statement = statement.offset((page - 1) * page_size).limit(page_size)
            contacts = (await session.execute(statement)).all()
            results = []
            for contact, consent, meeting_count, last_activity, next_meeting in contacts:
                item = as_dict(contact)
                item["consent_status"] = consent.status if consent else "unknown"
                item["consent_source"] = consent.source if consent else None
                item["consent_captured_at"] = consent.captured_at if consent else None
                item["meeting_count"] = meeting_count or 0
                item["next_meeting"] = next_meeting
                item["last_activity"] = last_activity or contact.updated_at
                results.append(item)
            return (
                {"items": results, "total": total, "page": page, "page_size": page_size}
                if page is not None
                else results
            )

    async def save_contact(
        self, values: dict[str, Any], contact_id: int | None = None
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            contact = (
                await session.get(Contact, contact_id, with_for_update=True)
                if contact_id else Contact()
            )
            if contact is None:
                return None
            duplicate = await session.scalar(
                select(Contact.id)
                .where(
                    Contact.phone.in_(phone_aliases(values["phone"])),
                    Contact.id != (contact_id or 0),
                )
                .limit(1)
            )
            if duplicate is not None:
                raise ValueError("A contact with this phone number already exists")
            if contact_id and values.get("phone") != contact.phone:
                conversation = await session.scalar(
                    select(Conversation).where(Conversation.contact_id == contact_id)
                )
                if conversation:
                    raise ValueError(
                        "This contact has a WhatsApp conversation. Its phone number cannot be changed here."
                    )
                await session.execute(
                    update(Meeting)
                    .where(Meeting.contact_id == contact_id)
                    .values(phone=values["phone"])
                )
                new_phone = values["phone"]
                if (
                    contact.phone not in phone_aliases(new_phone)
                    and new_phone not in phone_aliases(contact.phone)
                ):
                    consent = await session.get(ContactConsent, contact_id, with_for_update=True)
                    if consent:
                        consent.status = "unknown"
                        consent.source = None
                        consent.captured_at = None
                        consent.revoked_at = None
                        consent.evidence = {}
            writable_fields = {
                "name",
                "phone",
                "email",
                "company",
                "designation",
                "city",
                "source",
                "lead_stage",
                "lead_status",
                "assigned_to",
                "notes",
            }
            for key, value in values.items():
                if key not in writable_fields:
                    continue
                if key == "assigned_to" and isinstance(value, str):
                    value = value.strip() or None
                setattr(contact, key, value)
            session.add(contact)
            try:
                await session.commit()
            except IntegrityError as exc:
                raise ValueError("A contact with this phone number already exists") from exc
            await session.refresh(contact)
            return as_dict(contact)

    async def import_contacts(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        writable_fields = {
            "name",
            "phone",
            "email",
            "company",
            "designation",
            "city",
            "lead_stage",
            "lead_status",
            "assigned_to",
            "notes",
        }
        async with self.database.session_factory() as session:
            phones = {alias for row in rows for alias in phone_aliases(row["phone"])}
            existing = set(
                (
                    await session.scalars(select(Contact.phone).where(Contact.phone.in_(phones)))
                ).all()
            )
            added = 0
            for row in rows:
                if any(alias in existing for alias in phone_aliases(row["phone"])):
                    continue
                existing.add(row["phone"])
                filtered = {k: v for k, v in row.items() if k in writable_fields}
                session.add(Contact(**{**filtered, "source": "crm_import"}))
                added += 1
            try:
                await session.commit()
            except IntegrityError as exc:
                raise ValueError(
                    "A contact was added concurrently; refresh and retry the import"
                ) from exc
            return {"added": added, "duplicates": len(rows) - added}

    async def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            contact = await session.get(Contact, contact_id)
            if not contact:
                return None
            result = as_dict(contact)
            consent = await session.get(ContactConsent, contact.id)
            result["consent_status"] = consent.status if consent else "unknown"
            result["consent_source"] = consent.source if consent else None
            result["consent_captured_at"] = consent.captured_at if consent else None
            bundle = await self._load_contact_context_in_session(session, contact_id, contact)
            result["meetings"] = bundle["meetings"]
            result["deals"] = bundle["deals"]
            result["tasks"] = bundle["tasks"]
            result["conversation_id"] = bundle["conversation_id"]
            return result

    async def analytics(self) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            now = datetime.now(UTC)
            today_start = (
                now.astimezone(ZoneInfo("Asia/Kolkata"))
                .replace(hour=0, minute=0, second=0, microsecond=0)
                .astimezone(UTC)
            )
            today_end = today_start + timedelta(days=1)
            total = await session.scalar(select(func.count(Meeting.id))) or 0
            upcoming = (
                await session.scalar(
                    select(func.count(Meeting.id)).where(
                        Meeting.start_at >= datetime.now(UTC),
                        Meeting.status.in_(["requested", "confirmed", "scheduled"]),
                    )
                )
                or 0
            )
            contacts = await session.scalar(select(func.count(Contact.id))) or 0
            today = (
                await session.scalar(
                    select(func.count(Meeting.id)).where(
                        Meeting.start_at >= today_start,
                        Meeting.start_at < today_end,
                        Meeting.status.not_in(["cancelled", "no_show"]),
                    )
                )
                or 0
            )
            by_status_rows = (
                await session.execute(
                    select(Meeting.status, func.count(Meeting.id)).group_by(Meeting.status)
                )
            ).all()
            by_stage_rows = (
                await session.execute(
                    select(Meeting.lead_stage, func.count(Meeting.id)).group_by(Meeting.lead_stage)
                )
            ).all()
            by_source_rows = (
                await session.execute(
                    select(Meeting.source, func.count(Meeting.id)).group_by(Meeting.source)
                )
            ).all()
            recent = (
                await session.scalars(select(Meeting).order_by(Meeting.created_at.desc()).limit(8))
            ).all()
            trend_rows = (
                await session.execute(
                    select(
                        func.to_char(Meeting.created_at, "YYYY-MM").label("month"),
                        func.count(Meeting.id),
                    )
                    .where(Meeting.created_at >= now - timedelta(days=365))
                    .group_by("month")
                    .order_by("month")
                )
            ).all()
            return {
                "total_meetings": total,
                "upcoming_meetings": upcoming,
                "total_contacts": contacts,
                "today_meetings": today,
                "new_requests": sum(
                    count for status, count in by_status_rows if status == "requested"
                ),
                "by_status": [{"status": key, "count": count} for key, count in by_status_rows],
                "by_stage": [{"stage": key, "count": count} for key, count in by_stage_rows],
                "by_source": [{"source": key, "count": count} for key, count in by_source_rows],
                "recent_meetings": [as_dict(row) for row in recent],
                "monthly_trend": [{"month": month, "count": count} for month, count in trend_rows],
            }

    async def notification_settings(self) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, "notifications")
            return dict(row.value) if row else dict(DEFAULT_NOTIFICATION_SETTINGS)

    async def save_notification_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, "notifications")
            if row is None:
                row = AppSetting(key="notifications", value=values)
                session.add(row)
            else:
                row.value = values
            await session.commit()
            return dict(values)

    async def list_deliveries(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (
                await session.execute(
                    select(NotificationDelivery, Meeting)
                    .join(Meeting, Meeting.id == NotificationDelivery.meeting_id)
                    .order_by(NotificationDelivery.sent_at.desc())
                    .limit(limit)
                )
            ).all()
            results = []
            for delivery, meeting in rows:
                item = as_dict(delivery)
                item["name"] = meeting.name
                item["start_at"] = meeting.start_at
                results.append(item)
            return results

    async def claim_notification_delivery(
        self,
        meeting: dict[str, Any],
        kind: str,
        message: str,
        now: datetime,
        *,
        marketing: bool = False,
    ) -> int | None:
        async with self.database.session_factory() as session:
            current = await session.get(Meeting, meeting["id"], with_for_update=True)
            if (
                current is None
                or current.start_at != meeting["start_at"]
                or current.phone != meeting["phone"]
            ):
                return None
            slot_id, slot_changed_at = (await session.execute(
                select(MeetingHistory.id, MeetingHistory.created_at)
                .where(MeetingHistory.meeting_id == current.id, MeetingHistory.action == "start_at_changed")
                .order_by(MeetingHistory.id.desc())
                .limit(1)
            )).first() or (0, current.created_at)
            if slot_id != meeting["slot_revision"]:
                return None
            reminder = kind == "reminder"
            if reminder:
                if current.status not in {"confirmed", "scheduled"} or current.start_at <= now:
                    return None
            elif (
                current.status != "completed"
                or await session.scalar(self._notification_completion(current.id)) != meeting["completed_at"]
            ):
                return None
            if marketing:
                contact = await session.get(Contact, current.contact_id, with_for_update=True)
                if not await self._contact_opted_in(session, contact, current.phone, lock=True):
                    raise ValueError("This contact has not opted in to WhatsApp marketing messages")
            if await session.scalar(
                select(self._notification_attempt_exists(current.id, kind, slot_id, slot_changed_at))
            ):
                return None
            statement = pg_insert(NotificationDelivery).values(
                meeting_id=current.id,
                notification_key=f"{kind}@{slot_id}",
                recipient=current.phone,
                message=message,
                status="sending",
            )
            claim = statement.on_conflict_do_update(
                index_elements=["meeting_id", "notification_key"],
                set_={
                    "status": "sending",
                    "recipient": statement.excluded.recipient,
                    "message": statement.excluded.message,
                    "error": None,
                    "sent_at": func.now(),
                },
                where=and_(
                    NotificationDelivery.status == "failed",
                    NotificationDelivery.wa_message_id.is_(None),
                ),
            ).returning(NotificationDelivery.id)
            delivery_id = await session.scalar(claim)
            await session.commit()
            return delivery_id

    async def finish_notification_delivery(
        self,
        delivery_id: int,
        status: str,
        *,
        wa_message_id: str | None = None,
        error: str | None = None,
    ) -> None:
        async with self.database.session_factory() as session:
            if wa_message_id:
                await lock_message_receipt(session, wa_message_id)
                receipt = await session.get(EarlyMessageReceipt, wa_message_id)
                if receipt and receipt_advances(status, receipt.status):
                    status, error = receipt.status, receipt.error
            await session.execute(
                update(NotificationDelivery)
                .where(NotificationDelivery.id == delivery_id, NotificationDelivery.status == "sending")
                .values(status=status, wa_message_id=wa_message_id, error=error)
            )
            await session.commit()

    async def recover_notification_deliveries(self) -> None:
        async with self.database.session_factory() as session:
            await session.execute(
                update(NotificationDelivery)
                .where(
                    NotificationDelivery.status == "sending",
                    NotificationDelivery.sent_at < datetime.now(UTC) - timedelta(minutes=10),
                )
                .values(status="uncertain", error="Send result was not recorded. Verify delivery before retrying.")
            )
            await session.commit()

    async def add_delivery(self, **values: Any) -> None:
        async with self.database.session_factory() as session:
            statement = pg_insert(NotificationDelivery).values(**values)
            statement = statement.on_conflict_do_update(
                index_elements=["meeting_id", "notification_key"],
                set_={
                    "status": statement.excluded.status,
                    "message": statement.excluded.message,
                    "wa_message_id": statement.excluded.wa_message_id,
                    "error": statement.excluded.error,
                    "sent_at": func.now(),
                },
                where=and_(
                    NotificationDelivery.status == "failed",
                    NotificationDelivery.wa_message_id.is_(None),
                ),
            )
            await session.execute(statement)
            await session.commit()

    async def record_notification_failure(
        self, meeting: dict[str, Any], key: str, message: str, error: str
    ) -> None:
        await self.add_delivery(
            meeting_id=meeting["id"],
            notification_key=key,
            recipient=meeting["phone"],
            message=message,
            status="failed",
            error=error[:2000],
        )

    @staticmethod
    def _notification_completion(meeting_id: int | None = None):
        return (
            select(func.max(MeetingHistory.created_at))
            .where(
                MeetingHistory.meeting_id == (Meeting.id if meeting_id is None else meeting_id),
                MeetingHistory.action.in_(("meeting_created", "status_changed")),
                MeetingHistory.new_value == "completed",
            )
            .correlate(Meeting)
        )

    @staticmethod
    def _notification_attempt_exists(
        meeting_id, kind: str, slot_id, slot_changed_at
    ):
        legacy_key = (
            NotificationDelivery.notification_key.op("~")(r"^reminder:[0-9]+$")
            if kind == "reminder"
            else NotificationDelivery.notification_key == kind
        )
        return (
            select(NotificationDelivery.id)
            .where(
                NotificationDelivery.meeting_id == meeting_id,
                or_(
                    NotificationDelivery.status != "failed",
                    NotificationDelivery.wa_message_id.is_not(None),
                ),
                or_(
                    NotificationDelivery.notification_key == func.concat(kind, "@", slot_id),
                    and_(legacy_key, NotificationDelivery.sent_at >= slot_changed_at),
                ),
            )
            .correlate(Meeting)
            .exists()
        )

    async def notification_candidates(
        self, kind: str, start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            revisions = (
                select(func.max(MeetingHistory.id))
                .where(MeetingHistory.meeting_id == Meeting.id, MeetingHistory.action == "start_at_changed")
                .correlate(Meeting)
                .scalar_subquery()
            )
            slot_changed_at = (
                select(MeetingHistory.created_at)
                .where(MeetingHistory.id == revisions)
                .scalar_subquery()
            )
            slot_id = func.coalesce(revisions, 0).label("slot_revision")
            completed_at = self._notification_completion().scalar_subquery().label("completed_at")
            reminder = kind == "reminder"
            anchor = Meeting.start_at if reminder else completed_at
            statuses = ("confirmed", "scheduled") if reminder else ("completed",)
            rows = await session.execute(
                select(Meeting, slot_id, completed_at)
                .where(
                    Meeting.status.in_(statuses),
                    anchor > start,
                    anchor <= end,
                    ~self._notification_attempt_exists(
                        Meeting.id, kind, slot_id, func.coalesce(slot_changed_at, Meeting.created_at)
                    ),
                )
                .order_by(anchor, Meeting.id)
            )
            return [
                {**as_dict(meeting), "slot_revision": revision, "completed_at": completed}
                for meeting, revision, completed in rows
            ]

    async def create_template(self, values: dict[str, Any]) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = MessageTemplate(**values)
            session.add(row)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ValueError("A template with this name and language already exists") from exc
            await session.refresh(row)
            return as_dict(row)

    async def list_templates(self) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (
                await session.scalars(
                    select(MessageTemplate).order_by(MessageTemplate.updated_at.desc())
                )
            ).all()
            return [as_dict(row) for row in rows]

    async def get_template(self, template_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(MessageTemplate, template_id)
            return as_dict(row) if row else None

    async def update_template(
        self, template_id: int, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(MessageTemplate, template_id)
            if not row:
                return None
            for key, value in values.items():
                if hasattr(row, key):
                    setattr(row, key, value)
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def begin_template_submission(self, template_id: int) -> dict[str, Any] | None:
        """Claim one submission attempt so concurrent requests cannot call Meta twice."""
        async with self.database.session_factory() as session:
            row = await session.get(MessageTemplate, template_id, with_for_update=True)
            if not row:
                return None
            if row.status not in {"DRAFT", "REJECTED", "SUBMISSION_FAILED"}:
                return {**as_dict(row), "submission_conflict": True}
            row.status = "SUBMITTING"
            row.rejection_reason = None
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def update_template_draft(
        self, template_id: int, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(MessageTemplate, template_id, with_for_update=True)
            if not row:
                return None
            if row.status not in {"DRAFT", "REJECTED", "SUBMISSION_FAILED"}:
                raise ValueError(
                    "Approved or submitted templates cannot be edited; duplicate it instead"
                )
            for key, value in values.items():
                if hasattr(row, key):
                    setattr(row, key, value)
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def finish_template_submission(
        self, template_id: int, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(MessageTemplate, template_id, with_for_update=True)
            if not row:
                return None
            # A concurrent Meta sync may already have produced a stronger result.
            if row.status != "SUBMITTING":
                return as_dict(row)
            for key, value in values.items():
                if hasattr(row, key):
                    setattr(row, key, value)
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def recover_template_submission(
        self, template_id: int, expected_status: str, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(MessageTemplate, template_id, with_for_update=True)
            if not row:
                return None
            if row.status != expected_status:
                return as_dict(row)
            for key, value in values.items():
                if hasattr(row, key):
                    setattr(row, key, value)
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def update_template_from_meta(
        self, name: str, language: str, values: dict[str, Any]
    ) -> None:
        template = pg_insert(MessageTemplate).values(
            name=name,
            language=language,
            **({"category": "UTILITY", "status": "PENDING", "body": "Imported from Meta"} | values),
        )
        incoming_sync_time = template.excluded.synced_at
        async with self.database.session_factory() as session, session.begin():
            await session.execute(
                template.on_conflict_do_update(
                    index_elements=[MessageTemplate.name, MessageTemplate.language],
                    set_={**values, "updated_at": func.now()},
                    where=or_(
                        MessageTemplate.synced_at.is_(None),
                        MessageTemplate.synced_at <= incoming_sync_time,
                    ),
                )
            )

    async def apply_template_status(
        self, meta_id: str, status: str, reason: str | None, occurred_at: datetime
    ) -> None:
        async with self.database.session_factory() as session, session.begin():
            await session.execute(
                update(MessageTemplate)
                .where(
                    MessageTemplate.meta_template_id == meta_id,
                    or_(MessageTemplate.synced_at.is_(None), MessageTemplate.synced_at < occurred_at),
                )
                .values(status=status, rejection_reason=reason, synced_at=occurred_at)
            )

    # -- WABA campaigns -------------------------------------------------

    async def save_media_asset(self, values: dict[str, Any]) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = MediaAsset(**values)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def get_media_asset(self, asset_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(MediaAsset, asset_id)
            return as_dict(row) if row else None

    async def set_asset_meta_id(self, asset_id: int, media_id: str) -> None:
        async with self.database.session_factory() as session:
            row = await session.get(MediaAsset, asset_id)
            if row:
                row.meta_media_id = media_id
                await session.commit()

    async def set_contact_consent(
        self,
        contact_id: int,
        status: str,
        source: str | None,
        captured_at: datetime | None,
        evidence: dict[str, Any] | None = None,
        *,
        expected_phone: str | None = None,
    ) -> bool:
        async with self.database.session_factory() as session:
            contact = await session.get(Contact, contact_id, with_for_update=True)
            if contact is None:
                return False
            if expected_phone is not None and contact.phone != expected_phone:
                raise ValueError("This contact's phone number changed. Reopen it before saving consent.")
            row = await session.get(ContactConsent, contact_id, with_for_update=True)
            if row is None:
                row = ContactConsent(contact_id=contact_id)
                session.add(row)
            row.status = status
            row.source = source
            row.captured_at = captured_at
            row.revoked_at = datetime.now(UTC) if status == "opted_out" else None
            row.evidence = evidence or {}
            await session.commit()
            return True

    async def list_recipient_lists(self) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (await session.scalars(select(RecipientList).order_by(RecipientList.name))).all()
            entries = (await session.execute(
                select(
                    RecipientListMember.list_id, Contact.id, Contact.name, Contact.phone,
                    ContactConsent.status, self._marketing_stopped().label("stopped"),
                )
                .join(Contact, Contact.id == RecipientListMember.contact_id)
                .outerjoin(ContactConsent, ContactConsent.contact_id == Contact.id)
                .order_by(Contact.name, Contact.id)
            )).all()
            members: dict[int, list[tuple]] = {}
            for list_id, contact_id, name, phone, status, stopped in entries:
                members.setdefault(list_id, []).append((contact_id, name, phone, status, stopped))
            results: list[dict[str, Any]] = []
            for row in rows:
                item = as_dict(row)
                group = members.get(row.id, [])
                item["recipient_count"] = sum(status == "opted_in" and not stopped for _, _, _, status, stopped in group)
                if row.list_type != "static":
                    item["recipient_count"] = len(await self._resolve_list_rows(session, row))
                item["member_ids"] = [contact_id for contact_id, *_ in group]
                item["unavailable_members"] = [
                    {"id": contact_id, "name": name, "phone": phone}
                    for contact_id, name, phone, status, stopped in group
                    if status != "opted_in" or stopped
                ]
                results.append(item)
            return results

    async def members_have_consent(
        self, member_ids: list[int], existing_list_id: int | None = None
    ) -> bool:
        unique_ids = set(member_ids)
        if not unique_ids:
            return False
        async with self.database.session_factory() as session:
            eligible_ids = set(
                (
                    await session.scalars(
                        select(ContactConsent.contact_id).join(Contact, Contact.id == ContactConsent.contact_id).where(
                            ContactConsent.contact_id.in_(unique_ids),
                            ~self._marketing_stopped(),
                            ContactConsent.status == "opted_in",
                        )
                    )
                ).all()
            )
            if existing_list_id:
                eligible_ids.update(
                    (
                        await session.scalars(
                            select(RecipientListMember.contact_id).where(
                                RecipientListMember.list_id == existing_list_id,
                                RecipientListMember.contact_id.in_(unique_ids),
                            )
                        )
                    ).all()
                )
            return unique_ids.issubset(eligible_ids)

    async def freeze_dynamic_recipient_lists(self) -> None:
        """Keep current eligible members when retiring old filter-based audiences."""
        async with self.database.session_factory.begin() as session:
            rows = (
                await session.scalars(
                    select(RecipientList)
                    .where(RecipientList.list_type == "dynamic")
                    .with_for_update()
                )
            ).all()
            for row in rows:
                members = await self._resolve_list_rows(session, row)
                existing_ids = set(
                    (
                        await session.scalars(
                            select(RecipientListMember.contact_id).where(
                                RecipientListMember.list_id == row.id
                            )
                        )
                    ).all()
                )
                for member in members:
                    if member["id"] not in existing_ids:
                        session.add(RecipientListMember(list_id=row.id, contact_id=member["id"]))
                row.list_type = "static"
                row.filters = {}

    async def create_recipient_list(self, values: dict[str, Any]) -> dict[str, Any]:
        member_ids = list(values.pop("member_ids", []))
        async with self.database.session_factory() as session:
            row = RecipientList(**values)
            session.add(row)
            await session.flush()
            if row.list_type == "static":
                for contact_id in sorted(set(member_ids)):
                    session.add(RecipientListMember(list_id=row.id, contact_id=contact_id))
            await session.commit()
            await session.refresh(row)
            item = as_dict(row)
            item["recipient_count"] = len(await self._resolve_list_rows(session, row))
            return item

    async def update_recipient_list(
        self, list_id: int, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        member_ids = values.pop("member_ids", None)
        async with self.database.session_factory() as session:
            row = await session.get(RecipientList, list_id)
            if not row:
                return None
            for key, value in values.items():
                setattr(row, key, value)
            if member_ids is not None:
                await session.execute(
                    delete(RecipientListMember).where(RecipientListMember.list_id == list_id)
                )
                if row.list_type == "static":
                    for contact_id in sorted(set(member_ids)):
                        session.add(RecipientListMember(list_id=list_id, contact_id=contact_id))
            await session.commit()
            item = as_dict(row)
            item["recipient_count"] = len(await self._resolve_list_rows(session, row))
            return item

    async def delete_recipient_list(self, list_id: int) -> bool:
        async with self.database.session_factory() as session:
            row = await session.get(RecipientList, list_id)
            if not row:
                return False
            await session.delete(row)
            await session.commit()
            return True

    async def resolve_recipient_list(self, list_id: int) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            row = await session.get(RecipientList, list_id)
            return await self._resolve_list_rows(session, row) if row else []

    @staticmethod
    def _marketing_stopped():
        phone = case(
            (Contact.phone.op("~")(r"^[6-9][0-9]{9}$"), func.concat("91", Contact.phone)),
            else_=Contact.phone,
        )
        return select(WhatsAppMarketingStop.phone).where(WhatsAppMarketingStop.phone == phone).exists()

    async def _resolve_list_rows(self, session: Any, row: RecipientList) -> list[dict[str, Any]]:
        statement = (
            select(Contact, ContactConsent)
            .join(ContactConsent, ContactConsent.contact_id == Contact.id)
            .where(ContactConsent.status == "opted_in", ~self._marketing_stopped())
        )
        if row.list_type == "static":
            statement = statement.join(
                RecipientListMember, RecipientListMember.contact_id == Contact.id
            ).where(RecipientListMember.list_id == row.id)
        else:
            filters = row.filters or {}
            for key in ("lead_stage", "city", "source"):
                value = filters.get(key)
                if value:
                    statement = statement.where(getattr(Contact, key) == value)
        records = (await session.execute(statement.order_by(Contact.name))).all()
        return [
            {
                **as_dict(contact),
                "consent_source": consent.source,
                "consent_captured_at": consent.captured_at,
                "consent_evidence": consent.evidence,
            }
            for contact, consent in records
        ]

    async def contact_opted_in(self, contact_id: int | None, phone: str) -> bool:
        if contact_id is None:
            return False
        async with self.database.session_factory() as session:
            contact = await session.get(Contact, contact_id)
            return await self._contact_opted_in(session, contact, phone)

    async def record_whatsapp_marketing_stop(self, phone: str, occurred_at: datetime) -> None:
        async with self.database.session_factory() as session, session.begin():
            # The same per-number lock is used by send reservations.
            await lock_message_receipt(session, f"marketing:{phone}")
            statement = pg_insert(WhatsAppMarketingStop).values(phone=phone, stopped_at=occurred_at)
            await session.execute(statement.on_conflict_do_update(
                index_elements=[WhatsAppMarketingStop.phone],
                set_={"stopped_at": func.greatest(
                    WhatsAppMarketingStop.stopped_at, statement.excluded.stopped_at
                )},
            ))

    async def _contact_opted_in(
        self, session: Any, contact: Contact | None, phone: str, *, lock: bool = False
    ) -> bool:
        if not contact or contact.phone not in phone_aliases(phone):
            return False
        canonical = f"91{phone}" if len(phone) == 10 and phone[0] in "6789" else phone
        if lock:
            await lock_message_receipt(session, f"marketing:{canonical}")
        if await session.get(WhatsAppMarketingStop, canonical):
            return False
        statement = (
            select(ContactConsent)
            .join(Contact, Contact.id == ContactConsent.contact_id)
            .where(Contact.phone.in_(phone_aliases(phone)))
            .order_by(ContactConsent.contact_id)
        )
        if lock:
            statement = statement.with_for_update(of=ContactConsent)
        consents = list(await session.scalars(statement))
        return (
            any(item.contact_id == contact.id and item.status == "opted_in" for item in consents)
            and all(item.status != "opted_out" for item in consents)
        )
