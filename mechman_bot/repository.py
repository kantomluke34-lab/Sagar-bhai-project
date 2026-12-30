"""Database operations used by the API, WABA webhook, and scheduler."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from .database import (
    AppSetting,
    Campaign,
    CampaignDelivery,
    CampaignEvent,
    CampaignRecipient,
    CampaignRun,
    Contact,
    ContactConsent,
    Conversation,
    Database,
    DMFlow,
    DMFlowExecution,
    DMFlowExecutionEvent,
    DMFlowVersion,
    MediaAsset,
    Meeting,
    MeetingHistory,
    Message,
    MessageTemplate,
    NotificationDelivery,
    RecipientList,
    RecipientListMember,
    User,
    as_dict,
)
from .dm_flows import FlowGraph, graph_checksum, graph_indexes
from .waba import CAMPAIGN_RETRY_SEND_DELAY, SENDER_THROTTLE_CODES

THROTTLE_SETTING = "waba_throttle"
RETRY_BACKOFF_MINUTES = (15, 30, 60, 120)


def _cooldown_until(setting: AppSetting | None) -> datetime | None:
    if setting:
        try:
            until = datetime.fromisoformat(str(setting.value.get("until")))
            return until if until.tzinfo else None
        except (TypeError, ValueError):
            pass
    return None


def _retryable_delivery(delivery: CampaignDelivery) -> bool:
    error = (delivery.error or "").lower()
    return (
        delivery.status == "failed"
        and not (delivery.delivered_at or delivery.read_at)
        and delivery.meta_error_code not in {131026, 131049, 131050}
        and not any(
            phrase in error
            for phrase in ("undeliverable", "healthy ecosystem", "verify delivery", "no longer opted in")
        )
        and (
            not delivery.wa_message_id
            or delivery.meta_error_code is not None
            or bool(error)
        )
    )


def _rate_limited_delivery(delivery: CampaignDelivery) -> bool:
    error = (delivery.error or "").lower()
    return (
        delivery.meta_error_code in SENDER_THROTTLE_CODES
        or error.startswith("[meta_throttled]")
        or "too many messages sent from this phone number" in error
    )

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


def phone_aliases(phone: str) -> list[str]:
    if len(phone) == 12 and phone.startswith("91") and phone[2] in "6789":
        return [phone, phone[2:]]
    return [phone]


class CRMRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def seed(self, username: str, password_hash: str) -> None:
        async with self.database.session_factory() as session:
            user = await session.scalar(
                select(User).where(func.lower(User.username) == username.lower())
            )
            if user is None:
                session.add(
                    User(username=username, full_name="Mechman Admin", password_hash=password_hash)
                )
            setting = await session.get(AppSetting, "notifications")
            if setting is None:
                session.add(AppSetting(key="notifications", value=DEFAULT_NOTIFICATION_SETTINGS))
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

    async def update_user_password(self, user_id: int, password_hash: str) -> bool:
        async with self.database.session_factory() as session:
            row = await session.get(User, user_id)
            if not row:
                return False
            row.password_hash = password_hash
            await session.commit()
            return True

    async def upsert_conversation(
        self, phone: str, display_name: str = "", source: str = "whatsapp"
    ) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            contact = await session.scalar(select(Contact).where(Contact.phone == phone))
            if contact is None:
                contact = Contact(
                    name=display_name or "WhatsApp contact", phone=phone, source=source
                )
                session.add(contact)
                await session.flush()
            elif display_name and contact.name in {"", "WhatsApp contact"}:
                contact.name = display_name
            conversation = await session.scalar(
                select(Conversation).where(Conversation.phone == phone)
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

    async def save_bot_state(self, conversation_id: int, state: dict[str, Any]) -> None:
        async with self.database.session_factory() as session:
            conversation = await session.get(Conversation, conversation_id)
            if conversation:
                conversation.bot_state = state
                conversation.language = str(state.get("language", conversation.language))
                await session.commit()

    async def list_conversations(self, query: str = "") -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            statement = (
                select(Conversation)
                .options(selectinload(Conversation.contact))
                .order_by(Conversation.last_message_at.desc().nullslast(), Conversation.id.desc())
            )
            if query:
                pattern = f"%{query}%"
                statement = statement.join(Contact).where(
                    or_(
                        Contact.name.ilike(pattern),
                        Contact.phone.ilike(pattern),
                        Contact.company.ilike(pattern),
                        select(Message.id)
                        .where(
                            Message.conversation_id == Conversation.id, Message.body.ilike(pattern)
                        )
                        .exists(),
                    )
                )
            rows = (await session.scalars(statement)).all()
            results = []
            for row in rows:
                item = as_dict(row)
                item["contact_name"] = row.contact.name
                last = await session.scalar(
                    select(Message)
                    .where(Message.conversation_id == row.id)
                    .order_by(Message.occurred_at.desc())
                    .limit(1)
                )
                item["last_message"] = last.body if last else ""
                results.append(item)
            return results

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
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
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
            conversation = await session.get(Conversation, conversation_id)
            if conversation:
                conversation.last_message_at = message.occurred_at
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return None
            await session.refresh(message)
            return as_dict(message)

    async def list_messages(
        self, conversation_id: int, limit: int = 200, offset: int = 0
    ) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (
                await session.scalars(
                    select(Message)
                    .where(Message.conversation_id == conversation_id)
                    .order_by(Message.occurred_at.desc(), Message.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
            return [as_dict(row) for row in reversed(rows)]

    async def within_service_window(self, conversation_id: int) -> bool:
        async with self.database.session_factory() as session:
            last_inbound = await session.scalar(
                select(func.max(Message.occurred_at)).where(
                    Message.conversation_id == conversation_id,
                    Message.direction == "inbound",
                )
            )
            return bool(last_inbound and last_inbound >= datetime.now(UTC) - timedelta(hours=24))

    async def update_message_status(
        self,
        wa_message_id: str,
        status: str,
        error: str | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
        *,
        campaign_delivery_id: int | None = None,
    ) -> None:
        ranks = {"pending": 0, "sending": 0, "accepted": 1, "sent": 2, "delivered": 3, "read": 4}
        sender_limited = status == "failed" and (
            error_code in SENDER_THROTTLE_CODES
            or (error_code is None and "too many messages sent from this phone number" in (error or "").lower())
        )

        def should_advance(current: str, incoming: str) -> bool:
            if current == "failed":
                return incoming in {"delivered", "read"}
            if current == "read":
                return False
            if incoming == "failed":
                return ranks.get(current, 0) < ranks["delivered"]
            return ranks.get(incoming, -1) >= ranks.get(current, 0)

        async with self.database.session_factory() as session:
            now = datetime.now(UTC)
            row = await session.scalar(
                select(Message).where(Message.wa_message_id == wa_message_id).with_for_update()
            )
            message_changed = row is not None and should_advance(row.status, status)
            if message_changed and row:
                row.status = status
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
            if run and delivery:
                # Campaign update paths acquire the campaign lock before the delivery lock.
                await session.get(Campaign, run.campaign_id, with_for_update=True)
                delivery = await session.get(
                    CampaignDelivery, delivery.id, with_for_update=True, populate_existing=True
                )
                if delivery and (
                    delivery.wa_message_id not in {None, wa_message_id}
                    or (delivery.wa_message_id is None and delivery.status == "skipped")
                ):
                    delivery = None
            delivery_changed = delivery is not None and should_advance(delivery.status, status)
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
                if run:
                    await self._refresh_campaign_counts(session, run.campaign_id)
            if sender_limited and (message_changed or delivery_changed or not (row or delivery)):
                await self._set_waba_throttle(
                    session,
                    error or "Meta temporarily limited this sender",
                    now=now,
                )
            if row or delivery or sender_limited:
                await session.commit()

    async def _set_waba_throttle(
        self, session: Any, reason: str, *, now: datetime, retry_after: int = 0
    ) -> None:
        await session.execute(
            pg_insert(AppSetting).values(key=THROTTLE_SETTING, value={}).on_conflict_do_nothing()
        )
        setting = await session.get(AppSetting, THROTTLE_SETTING, with_for_update=True)
        until = _cooldown_until(setting)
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
            until = _cooldown_until(await session.get(AppSetting, THROTTLE_SETTING))
            return until is not None and until > datetime.now(UTC)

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
            if contact is None:
                contact = Contact(
                    name=data["name"],
                    phone=data["phone"],
                    email=data.get("email"),
                    source=data.get("source", "web_form"),
                )
                session.add(contact)
                await session.flush()
            else:
                contact.name = data["name"] or contact.name
                contact.email = data.get("email") or contact.email
            if "lead_stage" in data:
                contact.lead_stage = data["lead_stage"]
            conversation = await session.scalar(
                select(Conversation).where(Conversation.contact_id == contact.id)
            )
            meeting = Meeting(
                contact_id=contact.id,
                conversation_id=conversation.id if conversation else None,
                **{
                    key: value
                    for key, value in data.items()
                    if key not in {"contact_id", "conversation_id"}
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
                statement = statement.where(Meeting.start_at >= datetime.fromisoformat(date_from))
            if date_to:
                statement = statement.where(
                    Meeting.start_at < datetime.fromisoformat(date_to) + timedelta(days=1)
                )
            rows = (await session.scalars(statement)).all()
            return [as_dict(row) for row in rows]

    async def get_meeting(self, meeting_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            meeting = await session.get(Meeting, meeting_id)
            if not meeting:
                return None
            result = as_dict(meeting)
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
            for key, value in values.items():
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
            if "lead_stage" in values:
                contact = await session.get(Contact, meeting.contact_id)
                if contact:
                    contact.lead_stage = values["lead_stage"]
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
                statement = statement.where(ContactConsent.status == consent_status)
                count_statement = count_statement.join(
                    ContactConsent, ContactConsent.contact_id == Contact.id
                ).where(ContactConsent.status == consent_status)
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
            contact = await session.get(Contact, contact_id) if contact_id else Contact()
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
            for key, value in values.items():
                setattr(contact, key, value)
            session.add(contact)
            try:
                await session.commit()
            except IntegrityError as exc:
                raise ValueError("A contact with this phone number already exists") from exc
            await session.refresh(contact)
            return as_dict(contact)

    async def import_contacts(self, rows: list[dict[str, Any]]) -> dict[str, int]:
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
                session.add(Contact(**{**row, "source": "crm_import"}))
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
            meetings = (
                await session.scalars(
                    select(Meeting)
                    .where(Meeting.contact_id == contact_id)
                    .order_by(Meeting.start_at.desc())
                )
            ).all()
            result["meetings"] = [as_dict(row) for row in meetings]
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

    async def delivery_exists(self, meeting_id: int, key: str) -> bool:
        async with self.database.session_factory() as session:
            count = await session.scalar(
                select(func.count(NotificationDelivery.id)).where(
                    NotificationDelivery.meeting_id == meeting_id,
                    NotificationDelivery.notification_key == key,
                    NotificationDelivery.status != "failed",
                )
            )
            return bool(count)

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
                where=NotificationDelivery.status == "failed",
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

    async def notification_candidates(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (
                await session.scalars(
                    select(Meeting).where(
                        Meeting.status.in_(["requested", "confirmed", "scheduled", "completed"]),
                        Meeting.start_at >= start,
                        Meeting.start_at <= end,
                    )
                )
            ).all()
            return [as_dict(row) for row in rows]

    async def create_template(self, values: dict[str, Any]) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = MessageTemplate(**values)
            session.add(row)
            await session.commit()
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
        async with self.database.session_factory() as session:
            row = await session.scalar(
                select(MessageTemplate).where(
                    MessageTemplate.name == name, MessageTemplate.language == language
                )
            )
            if row:
                for key, value in values.items():
                    setattr(row, key, value)
            else:
                row = MessageTemplate(
                    name=name,
                    language=language,
                    category=str(values.pop("category", "UTILITY")),
                    status=str(values.pop("status", "PENDING")),
                    body=str(values.pop("body", "Imported from Meta")),
                    **values,
                )
                session.add(row)
            await session.commit()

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

    # -- DM flows -------------------------------------------------------

    async def list_dm_flows(self, published_only: bool = False) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            statement = (
                select(DMFlow).where(DMFlow.archived.is_(False)).order_by(DMFlow.updated_at.desc())
            )
            if published_only:
                statement = statement.where(DMFlow.status == "published")
            rows = (await session.scalars(statement)).all()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = as_dict(row)
                version = await session.scalar(
                    select(DMFlowVersion)
                    .where(DMFlowVersion.flow_id == row.id)
                    .order_by(DMFlowVersion.version.desc())
                    .limit(1)
                )
                item["published_version"] = as_dict(version) if version else None
                results.append(item)
            return results

    async def get_dm_flow(self, flow_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(DMFlow, flow_id)
            if not row:
                return None
            item = as_dict(row)
            versions = (
                await session.scalars(
                    select(DMFlowVersion)
                    .where(DMFlowVersion.flow_id == flow_id)
                    .order_by(DMFlowVersion.version.desc())
                )
            ).all()
            item["versions"] = [as_dict(version) for version in versions]
            item["published_version"] = item["versions"][0] if item["versions"] else None
            return item

    async def get_dm_flow_version(self, version_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            version = await session.get(DMFlowVersion, version_id)
            if not version:
                return None
            flow = await session.get(DMFlow, version.flow_id)
            if not flow:
                return None
            return {**as_dict(version), "flow_name": flow.name, "flow_archived": flow.archived}

    async def create_dm_flow(
        self, name: str, description: str, graph: dict[str, Any], created_by: str
    ) -> dict[str, Any]:
        validated = FlowGraph.model_validate(graph).model_dump(mode="json")
        async with self.database.session_factory() as session:
            row = DMFlow(
                name=name.strip(),
                description=description.strip(),
                draft_graph=validated,
                created_by=created_by,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return {**as_dict(row), "versions": [], "published_version": None}

    async def update_dm_flow(
        self,
        flow_id: int,
        expected_version: int,
        name: str,
        description: str,
        graph: dict[str, Any],
    ) -> dict[str, Any] | None:
        validated = FlowGraph.model_validate(graph).model_dump(mode="json")
        async with self.database.session_factory() as session:
            row = await session.get(DMFlow, flow_id, with_for_update=True)
            if not row:
                return None
            if row.archived:
                raise ValueError("Archived flows cannot be edited")
            if row.draft_version != expected_version:
                raise ValueError("Flow changed in another session. Reload before saving.")
            row.name = name.strip()
            row.description = description.strip()
            row.draft_graph = validated
            row.draft_version += 1
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def publish_dm_flow(
        self, flow_id: int, expected_version: int, published_by: str
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            flow = await session.get(DMFlow, flow_id, with_for_update=True)
            if not flow:
                return None
            if flow.archived:
                raise ValueError("Archived flows cannot be published")
            if flow.draft_version != expected_version:
                raise ValueError("Flow changed in another session. Reload before publishing.")
            graph = FlowGraph.model_validate(flow.draft_graph).model_dump(mode="json")
            checksum = graph_checksum(graph)
            latest = await session.scalar(
                select(DMFlowVersion)
                .where(DMFlowVersion.flow_id == flow_id)
                .order_by(DMFlowVersion.version.desc())
                .limit(1)
            )
            if latest and latest.checksum == checksum:
                flow.status = "published"
                await session.commit()
                return as_dict(latest)
            version = DMFlowVersion(
                flow_id=flow.id,
                version=(latest.version + 1) if latest else 1,
                graph=graph,
                checksum=checksum,
                published_by=published_by,
            )
            session.add(version)
            flow.status = "published"
            await session.commit()
            await session.refresh(version)
            return as_dict(version)

    async def duplicate_dm_flow(self, flow_id: int, created_by: str) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            source = await session.get(DMFlow, flow_id)
            if not source:
                return None
            row = DMFlow(
                name=f"{source.name} copy",
                description=source.description,
                draft_graph=json.loads(json.dumps(source.draft_graph)),
                created_by=created_by,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def archive_dm_flow(self, flow_id: int, expected_version: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(DMFlow, flow_id, with_for_update=True)
            if not row:
                return None
            if row.draft_version != expected_version:
                raise ValueError("Flow changed in another session. Reload before archiving.")
            row.archived = True
            row.status = "archived"
            row.draft_version += 1
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def set_contact_consent(
        self,
        contact_id: int,
        status: str,
        source: str | None,
        captured_at: datetime | None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        async with self.database.session_factory() as session:
            row = await session.get(ContactConsent, contact_id)
            if row is None:
                row = ContactConsent(contact_id=contact_id)
                session.add(row)
            row.status = status
            row.source = source
            row.captured_at = captured_at
            row.revoked_at = datetime.now(UTC) if status == "opted_out" else None
            row.evidence = evidence or {}
            await session.commit()

    async def list_recipient_lists(self) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (await session.scalars(select(RecipientList).order_by(RecipientList.name))).all()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = as_dict(row)
                item["recipient_count"] = len(await self._resolve_list_rows(session, row))
                members = (
                    await session.execute(
                        select(Contact.id, Contact.name, Contact.phone, ContactConsent.status)
                        .join(RecipientListMember, RecipientListMember.contact_id == Contact.id)
                        .outerjoin(ContactConsent, ContactConsent.contact_id == Contact.id)
                        .where(RecipientListMember.list_id == row.id)
                        .order_by(Contact.name)
                    )
                ).all()
                item["member_ids"] = [contact_id for contact_id, _, _, _ in members]
                item["unavailable_members"] = [
                    {"id": contact_id, "name": name, "phone": phone}
                    for contact_id, name, phone, consent_status in members
                    if consent_status != "opted_in"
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
                        select(ContactConsent.contact_id).where(
                            ContactConsent.contact_id.in_(unique_ids),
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

    async def _resolve_list_rows(self, session: Any, row: RecipientList) -> list[dict[str, Any]]:
        statement = (
            select(Contact, ContactConsent)
            .join(ContactConsent, ContactConsent.contact_id == Contact.id)
            .where(ContactConsent.status == "opted_in")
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

    async def create_campaign(
        self, values: dict[str, Any], recipients: list[dict[str, Any]]
    ) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            key = values.get("idempotency_key")
            if key:
                existing = await session.scalar(
                    select(Campaign).where(Campaign.idempotency_key == key)
                )
                if existing:
                    if existing.request_hash != values.get("request_hash"):
                        raise ValueError("Idempotency key was already used for another campaign")
                    return as_dict(existing)
            campaign = Campaign(**values, total_recipients=len(recipients))
            session.add(campaign)
            try:
                await session.flush()
            except IntegrityError as exc:
                await session.rollback()
                if key:
                    existing = await session.scalar(
                        select(Campaign).where(Campaign.idempotency_key == key)
                    )
                    if existing:
                        if existing.request_hash != values.get("request_hash"):
                            raise ValueError(
                                "Idempotency key was already used for another campaign"
                            ) from exc
                        return as_dict(existing)
                raise
            seen: set[str] = set()
            for source in recipients:
                phone = str(source["phone"])
                if phone in seen:
                    continue
                seen.add(phone)
                if values["source_type"] == "list":
                    contact = await session.get(Contact, int(source["contact_id"]))
                    if contact is None or contact.phone != phone:
                        raise ValueError(
                            "Audience changed. Review the contacts and schedule again."
                        )
                    membership = await session.scalar(
                        select(RecipientListMember.id).where(
                            RecipientListMember.list_id == values["list_id"],
                            RecipientListMember.contact_id == contact.id,
                        )
                    )
                    consent = await session.get(ContactConsent, contact.id)
                    if membership is None or consent is None or consent.status != "opted_in":
                        raise ValueError(
                            "Audience changed. Review the opted-in contacts and schedule again."
                        )
                    if not consent.source or not consent.captured_at:
                        raise ValueError(
                            "An audience contact has incomplete WhatsApp permission details. Update the contact before scheduling."
                        )
                    session.add(
                        CampaignRecipient(
                            campaign_id=campaign.id,
                            contact_id=contact.id,
                            phone=phone,
                            name=str(source.get("name") or contact.name),
                            variables=json.loads(
                                json.dumps(source.get("variables") or {}, default=str)
                            ),
                            consent_source=consent.source,
                            consent_captured_at=consent.captured_at,
                            consent_evidence=dict(
                                source.get("consent_evidence") or consent.evidence or {}
                            ),
                        )
                    )
                    continue
                matches = (
                    await session.scalars(
                        select(Contact).where(Contact.phone.in_(phone_aliases(phone)))
                    )
                ).all()
                for candidate in matches:
                    prior_consent = await session.get(ContactConsent, candidate.id)
                    if prior_consent and prior_consent.status == "opted_out":
                        raise ValueError(
                            "A recipient has opted out. Remove them before scheduling."
                        )
                contact = next(
                    (item for item in matches if item.phone == phone),
                    matches[0] if matches else None,
                )
                if contact is None:
                    contact = Contact(
                        name=str(source.get("name") or "WhatsApp contact"),
                        phone=phone,
                        email=source.get("email") or None,
                        company=source.get("company") or None,
                        city=source.get("city") or None,
                        source=str(source.get("contact_source") or "campaign_import"),
                    )
                    session.add(contact)
                    await session.flush()
                consent = await session.get(ContactConsent, contact.id)
                if consent is None:
                    consent = ContactConsent(contact_id=contact.id)
                    session.add(consent)
                if consent.status == "opted_out":
                    raise ValueError("A recipient has opted out. Remove them before scheduling.")
                if consent.status != "opted_in":
                    consent.status = "opted_in"
                    consent.source = str(source["consent_source"])
                    consent.captured_at = source["consent_captured_at"]
                    consent.evidence = dict(source.get("consent_evidence") or {})
                session.add(
                    CampaignRecipient(
                        campaign_id=campaign.id,
                        contact_id=contact.id,
                        phone=phone,
                        name=str(source.get("name") or contact.name),
                        variables=json.loads(
                            json.dumps(source.get("variables") or {}, default=str)
                        ),
                        consent_source=str(source["consent_source"]),
                        consent_captured_at=source["consent_captured_at"],
                        consent_evidence=dict(source.get("consent_evidence") or {}),
                    )
                )
            campaign.total_recipients = len(seen)
            await session.commit()
            await session.refresh(campaign)
            return as_dict(campaign)

    async def list_campaigns(self, include_archived: bool = False) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            statement = (
                select(Campaign, MessageTemplate)
                .join(MessageTemplate, MessageTemplate.id == Campaign.template_id)
                .order_by(Campaign.created_at.desc())
            )
            if not include_archived:
                statement = statement.where(Campaign.archived_at.is_(None))
            rows = (await session.execute(statement)).all()
            return [
                {**as_dict(campaign), "template_name": template.name} for campaign, template in rows
            ]

    async def get_campaign(self, campaign_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            if not campaign:
                return None
            result = as_dict(campaign)
            template = await session.get(MessageTemplate, campaign.template_id)
            result["template"] = as_dict(template) if template else None
            if campaign.dm_flow_version_id:
                version = await session.get(DMFlowVersion, campaign.dm_flow_version_id)
                flow = await session.get(DMFlow, version.flow_id) if version else None
                result["dm_flow"] = (
                    {
                        "id": flow.id,
                        "name": flow.name,
                        "version_id": version.id,
                        "version": version.version,
                    }
                    if flow and version
                    else None
                )
            else:
                result["dm_flow"] = None
            events = (
                await session.scalars(
                    select(CampaignEvent)
                    .where(CampaignEvent.campaign_id == campaign_id)
                    .order_by(CampaignEvent.id.desc())
                )
            ).all()
            result["events"] = [as_dict(event) for event in events]
            recipients = (
                await session.scalars(
                    select(CampaignRecipient)
                    .where(CampaignRecipient.campaign_id == campaign_id)
                    .order_by(CampaignRecipient.id)
                )
            ).all()
            result["recipients"] = [as_dict(row) for row in recipients]
            runs = (
                await session.scalars(
                    select(CampaignRun)
                    .where(CampaignRun.campaign_id == campaign_id)
                    .order_by(CampaignRun.run_number.desc())
                )
            ).all()
            result["runs"] = [as_dict(row) for row in runs]
            if runs:
                deliveries = (
                    await session.execute(
                        select(CampaignDelivery, CampaignRecipient)
                        .join(
                            CampaignRecipient, CampaignRecipient.id == CampaignDelivery.recipient_id
                        )
                        .where(CampaignDelivery.run_id == runs[0].id)
                        .order_by(CampaignDelivery.id)
                    )
                ).all()
                result["deliveries"] = [
                    {**as_dict(delivery), "phone": recipient.phone, "name": recipient.name}
                    for delivery, recipient in deliveries
                ]
            else:
                result["deliveries"] = []
            return result

    async def set_campaign_status(
        self, campaign_id: int, action: str, actor: str
    ) -> dict[str, Any] | None:
        transitions = {
            "pause": ({"scheduled", "running"}, "paused"),
            "resume": ({"paused"}, "scheduled"),
            "cancel": ({"scheduled", "running", "paused"}, "cancelled"),
        }
        allowed, target = transitions[action]
        async with self.database.session_factory() as session:
            row = await session.get(Campaign, campaign_id, with_for_update=True)
            if not row:
                return None
            if row.archived_at:
                raise ValueError("Archived campaigns cannot be changed")
            if row.status not in allowed:
                raise ValueError(f"Campaign cannot {action} from {row.status}")
            old_status = row.status
            row.status = target
            if action == "resume" and row.scheduled_at < datetime.now(UTC):
                row.scheduled_at = datetime.now(UTC)
            session.add(
                CampaignEvent(
                    campaign_id=row.id,
                    action=action,
                    actor=actor,
                    old_status=old_status,
                    new_status=target,
                )
            )
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def retry_failed_campaign(self, campaign_id: int, created_by: str) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            original = await session.get(Campaign, campaign_id, with_for_update=True)
            if not original:
                raise ValueError("Campaign not found")
            if original.archived_at:
                raise ValueError("Archived campaigns cannot be retried")
            if original.source_type == "retry" and original.retry_of_run_id is None:
                raise ValueError("Retry history is unavailable. Verify delivery before sending again.")
            last_run = await session.scalar(
                select(CampaignRun)
                .where(CampaignRun.campaign_id == campaign_id)
                .order_by(CampaignRun.run_number.desc())
                .limit(1)
                .with_for_update()
            )
            if not last_run:
                raise ValueError("Campaign has not run yet")
            if last_run.status in {"running", "paused", "scheduled"} or not last_run.finished_at:
                raise ValueError("Wait for the campaign run to finish before retrying")
            existing_retry = await session.scalar(
                select(Campaign).where(Campaign.retry_of_run_id == last_run.id)
            )
            if existing_retry:
                return as_dict(existing_retry)
            rows = (await session.execute(
                select(CampaignRecipient, CampaignDelivery)
                .join(CampaignDelivery, CampaignDelivery.recipient_id == CampaignRecipient.id)
                .where(
                    CampaignDelivery.run_id == last_run.id,
                    CampaignDelivery.status == "failed",
                )
            )).all()
            failed = [(recipient, delivery) for recipient, delivery in rows if _retryable_delivery(delivery)]
            if not failed:
                raise ValueError("There are no eligible failed deliveries to retry")
            now = datetime.now(UTC)
            cooldown = _cooldown_until(await session.get(AppSetting, THROTTLE_SETTING))
            latest_failure = max(delivery.updated_at for _, delivery in failed)
            scheduled_at = max(
                now, cooldown or now, original.throttled_until or now,
                latest_failure + timedelta(minutes=RETRY_BACKOFF_MINUTES[0]),
            )
            if any(_rate_limited_delivery(delivery) for _, delivery in failed):
                # Also cover old runs whose rate limit predated the shared cooldown.
                level = min(
                    len(await self._retry_run_ids(session, original.retry_of_run_id)),
                    len(RETRY_BACKOFF_MINUTES) - 1,
                )
                scheduled_at = max(
                    scheduled_at,
                    latest_failure + timedelta(minutes=RETRY_BACKOFF_MINUTES[level]),
                )
            retry = Campaign(
                name=f"{original.name} — retry",
                template_id=original.template_id,
                asset_id=original.asset_id,
                dm_flow_version_id=original.dm_flow_version_id,
                source_type="retry",
                schedule_type="once",
                scheduled_at=scheduled_at,
                timezone=original.timezone,
                status="scheduled",
                parameter_mapping=original.parameter_mapping,
                throttle_seconds=max(CAMPAIGN_RETRY_SEND_DELAY, original.throttle_seconds),
                total_recipients=len(failed),
                created_by=created_by,
                retry_of_run_id=last_run.id,
            )
            session.add(retry)
            await session.flush()
            for source, _ in failed:
                session.add(
                    CampaignRecipient(
                        campaign_id=retry.id,
                        contact_id=source.contact_id,
                        phone=source.phone,
                        name=source.name,
                        variables=source.variables,
                        consent_source=source.consent_source,
                        consent_captured_at=source.consent_captured_at,
                        consent_evidence=source.consent_evidence,
                    )
                )
            await session.commit()
            await session.refresh(retry)
            return as_dict(retry)

    async def _retry_run_ids(self, session: Any, source_run_id: int | None) -> list[int]:
        if source_run_id is None:
            return []
        ancestors = select(CampaignRun.id).where(CampaignRun.id == source_run_id).cte(recursive=True)
        ancestors = ancestors.union(
            select(Campaign.retry_of_run_id)
            .join(CampaignRun, CampaignRun.campaign_id == Campaign.id)
            .join(ancestors, CampaignRun.id == ancestors.c.id)
            .where(Campaign.retry_of_run_id.is_not(None))
        )
        return list(await session.scalars(select(ancestors.c.id)))

    async def reserve_campaign_retry(
        self, source_run_id: int, delivery_id: int, phone: str
    ) -> bool:
        async with self.database.session_factory() as session:
            run_ids = await self._retry_run_ids(session, source_run_id)
            rows = (await session.scalars(
                select(CampaignDelivery)
                .join(CampaignRecipient, CampaignRecipient.id == CampaignDelivery.recipient_id)
                .where(CampaignDelivery.run_id.in_(run_ids), CampaignRecipient.phone == phone)
                .order_by(CampaignDelivery.id)
                .with_for_update(of=CampaignDelivery)
            )).all()
            eligible = bool(rows) and all(_retryable_delivery(row) for row in rows)
            reservation = await session.scalar(
                update(CampaignDelivery)
                .where(CampaignDelivery.id == delivery_id, CampaignDelivery.status == "pending")
                .values(
                    status="sending" if eligible else "skipped",
                    error=None if eligible else "Previous delivery status makes this retry ineligible",
                )
                .returning(CampaignDelivery.id)
            )
            await session.commit()
            return eligible and reservation is not None

    async def archive_campaign(
        self, campaign_id: int, confirm_name: str, actor: str
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(Campaign, campaign_id, with_for_update=True)
            if not row:
                return None
            if confirm_name.strip() != row.name:
                raise ValueError("Campaign name confirmation does not match")
            if row.archived_at:
                return as_dict(row)
            if row.status in {"scheduled", "running", "paused"}:
                raise ValueError("Cancel this campaign before archiving it")
            active_execution = await session.scalar(
                select(DMFlowExecution.id)
                .where(
                    DMFlowExecution.campaign_id == campaign_id,
                    DMFlowExecution.status.in_(
                        [
                            "running",
                            "waiting_reply",
                            "waiting_delay",
                            "processing_reply",
                            "processing_start",
                            "processing_delay",
                            "processing_timeout",
                        ]
                    ),
                )
                .limit(1)
            )
            if active_execution:
                raise ValueError("This campaign still has an active DM flow execution")
            row.archived_at = datetime.now(UTC)
            row.archived_by = actor
            session.add(
                CampaignEvent(
                    campaign_id=row.id,
                    action="archive",
                    actor=actor,
                    old_status=row.status,
                    new_status=row.status,
                    details={"archived": True},
                )
            )
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def claim_due_campaign(self) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            now = datetime.now(UTC)
            cooldown = _cooldown_until(await session.get(AppSetting, THROTTLE_SETTING))
            if cooldown and cooldown > now:
                return None
            campaign = await session.scalar(
                select(Campaign)
                .where(
                    Campaign.status == "scheduled",
                    Campaign.scheduled_at <= now,
                    or_(Campaign.throttled_until.is_(None), Campaign.throttled_until <= now),
                )
                .order_by(Campaign.scheduled_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if not campaign:
                return None
            paused_run = await session.scalar(
                select(CampaignRun)
                .where(CampaignRun.campaign_id == campaign.id, CampaignRun.status == "paused")
                .order_by(CampaignRun.run_number.desc())
                .limit(1)
            )
            if paused_run:
                campaign.status = "running"
                paused_run.status = "running"
                await session.commit()
                campaign_id, run_id = campaign.id, paused_run.id
                return await self._campaign_workload(campaign_id, run_id)
            campaign.status = "running"
            run_number = (
                await session.scalar(
                    select(func.coalesce(func.max(CampaignRun.run_number), 0)).where(
                        CampaignRun.campaign_id == campaign.id
                    )
                )
            ) + 1
            run = CampaignRun(
                campaign_id=campaign.id,
                run_number=run_number,
                scheduled_for=campaign.scheduled_at,
            )
            session.add(run)
            await session.flush()
            recipients = (
                await session.scalars(
                    select(CampaignRecipient).where(CampaignRecipient.campaign_id == campaign.id)
                )
            ).all()
            for recipient in recipients:
                session.add(CampaignDelivery(run_id=run.id, recipient_id=recipient.id))
            await session.commit()
            campaign_id, run_id = campaign.id, run.id
        return await self._campaign_workload(campaign_id, run_id)

    async def recover_stalled_campaigns(self) -> None:
        # A process can disappear after sending but before recording a response.
        # Mark pending items for review instead of automatically resending them.
        cutoff = datetime.now(UTC) - timedelta(minutes=10)
        async with self.database.session_factory() as session:
            campaigns = (
                await session.scalars(
                    select(Campaign)
                    .where(
                        Campaign.status == "running",
                        Campaign.updated_at < cutoff,
                    )
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for campaign in campaigns:
                run = await session.scalar(
                    select(CampaignRun)
                    .where(
                        CampaignRun.campaign_id == campaign.id,
                        CampaignRun.status == "running",
                    )
                    .order_by(CampaignRun.run_number.desc())
                    .limit(1)
                )
                campaign.status = "failed"
                if run:
                    run.status = "failed"
                    run.finished_at = datetime.now(UTC)
                    await session.execute(
                        update(CampaignDelivery)
                        .where(
                            CampaignDelivery.run_id == run.id,
                            CampaignDelivery.status.in_(("pending", "sending")),
                        )
                        .values(
                            status="uncertain",
                            error="Interrupted after work began; verify delivery with Meta before retrying.",
                        )
                    )
                await session.flush()
                await self._refresh_campaign_counts(session, campaign.id)
            await session.commit()

    async def _campaign_workload(self, campaign_id: int, run_id: int) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            template = await session.get(MessageTemplate, campaign.template_id)
            asset = await session.get(MediaAsset, campaign.asset_id) if campaign.asset_id else None
            rows = (
                await session.execute(
                    select(CampaignDelivery, CampaignRecipient)
                    .join(CampaignRecipient, CampaignRecipient.id == CampaignDelivery.recipient_id)
                    .where(CampaignDelivery.run_id == run_id, CampaignDelivery.status == "pending")
                    .order_by(CampaignDelivery.id)
                )
            ).all()
            return {
                "campaign": as_dict(campaign),
                "run": as_dict(run),
                "template": as_dict(template),
                "asset": as_dict(asset) if asset else None,
                "deliveries": [
                    {
                        "delivery_id": delivery.id,
                        "contact_id": recipient.contact_id,
                        "phone": recipient.phone,
                        "variables": recipient.variables,
                    }
                    for delivery, recipient in rows
                ],
            }

    async def campaign_status(self, campaign_id: int) -> str:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            if not campaign:
                return "missing"
            if campaign.status in {"cancelled", "paused"}:
                return str(campaign.status)
            now = datetime.now(UTC)
            cooldown = _cooldown_until(await session.get(AppSetting, THROTTLE_SETTING))
            if cooldown and cooldown > now or campaign.throttled_until and campaign.throttled_until > now:
                return "throttled"
            return str(campaign.status)

    async def contact_opted_in(self, contact_id: int | None, phone: str) -> bool:
        if contact_id is None:
            return False
        async with self.database.session_factory() as session:
            consent = await session.get(ContactConsent, contact_id)
            if not consent or consent.status != "opted_in":
                return False
            opted_out = await session.scalar(
                select(Contact.id)
                .join(
                    ContactConsent,
                    ContactConsent.contact_id == Contact.id,
                )
                .where(
                    Contact.phone.in_(phone_aliases(phone)), ContactConsent.status == "opted_out"
                )
                .limit(1)
            )
            return opted_out is None

    async def mark_campaign_delivery(
        self,
        delivery_id: int,
        status: str,
        *,
        wa_message_id: str | None = None,
        parameters: list[str] | None = None,
        error: str | None = None,
        meta_error_code: int | None = None,
    ) -> None:
        async with self.database.session_factory() as session:
            row = await session.get(CampaignDelivery, delivery_id)
            if not row:
                return
            run = await session.get(CampaignRun, row.run_id)
            if run:
                await session.get(Campaign, run.campaign_id, with_for_update=True)
            row = await session.get(
                CampaignDelivery, delivery_id, with_for_update=True, populate_existing=True
            )
            if not row:
                return
            # A successful acceptance commit may have completed even if its caller
            # lost the database response. Never downgrade that durable result.
            if row.status not in {"pending", "sending"}:
                if status == "accepted" and row.wa_message_id == wa_message_id:
                    row.rendered_parameters = parameters or []
                    row.attempts += 1
                    await session.commit()
                return
            row.status = status
            row.wa_message_id = wa_message_id
            row.rendered_parameters = parameters or []
            row.error = error
            row.meta_error_code = meta_error_code
            row.attempts += 1
            if status == "accepted":
                row.accepted_at = datetime.now(UTC)
            if run:
                await self._refresh_campaign_counts(session, run.campaign_id)
            await session.commit()

    async def _refresh_campaign_counts(self, session: Any, campaign_id: int) -> None:
        campaign = await session.get(Campaign, campaign_id)
        if not campaign:
            return
        latest_run = await session.scalar(
            select(CampaignRun.id)
            .where(CampaignRun.campaign_id == campaign_id)
            .order_by(CampaignRun.run_number.desc())
            .limit(1)
        )
        statuses = (
            await session.execute(
                select(CampaignDelivery.status, func.count(CampaignDelivery.id))
                .join(CampaignRun, CampaignRun.id == CampaignDelivery.run_id)
                .where(CampaignRun.id == latest_run)
                .group_by(CampaignDelivery.status)
            )
        ).all()
        counts = dict(statuses)
        campaign.sent_count = sum(
            counts.get(value, 0) for value in ("accepted", "sent", "delivered", "read")
        )
        campaign.failed_count = counts.get("failed", 0)
        campaign.uncertain_count = counts.get("uncertain", 0)
        campaign.delivered_count = counts.get("delivered", 0) + counts.get("read", 0)
        campaign.read_count = counts.get("read", 0)

    async def finish_campaign_run(self, campaign_id: int, run_id: int) -> None:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            if not campaign or not run:
                return
            counts = dict(
                (
                    await session.execute(
                        select(CampaignDelivery.status, func.count(CampaignDelivery.id))
                        .where(CampaignDelivery.run_id == run_id)
                        .group_by(CampaignDelivery.status)
                    )
                ).all()
            )
            failed = counts.get("failed", 0)
            uncertain = counts.get("uncertain", 0)
            total = sum(counts.values())
            if uncertain:
                outcome = "needs_review"
            elif total and failed == total:
                outcome = "failed"
            elif failed:
                outcome = "completed_with_failures"
            else:
                outcome = "completed"
            interrupted_status = (
                campaign.status if campaign.status in {"cancelled", "paused"} else None
            )
            run.status = interrupted_status or outcome
            run.finished_at = datetime.now(UTC)
            run.sent_count = sum(
                counts.get(value, 0) for value in ("accepted", "sent", "delivered", "read")
            )
            run.failed_count = counts.get("failed", 0)
            campaign.last_run_at = run.finished_at
            await self._refresh_campaign_counts(session, campaign_id)
            if interrupted_status:
                pass
            elif campaign.schedule_type == "once":
                campaign.status = outcome
                campaign.completed_at = run.finished_at
            else:
                increment = timedelta(days=1 if campaign.schedule_type == "daily" else 7)
                next_at = campaign.scheduled_at + increment
                while next_at <= datetime.now(UTC):
                    next_at += increment
                campaign.scheduled_at = next_at
                campaign.status = "scheduled"
            await session.commit()

    async def fail_campaign_run(
        self,
        campaign_id: int,
        run_id: int,
        error: str,
        *,
        pending_status: str = "failed",
    ) -> None:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            interrupted = bool(campaign and campaign.status in {"cancelled", "paused"})
            if campaign and not interrupted:
                campaign.status = "failed"
            if run:
                run.status = campaign.status if interrupted and campaign else "failed"
                run.finished_at = datetime.now(UTC)
                await session.execute(
                    update(CampaignDelivery)
                    .where(
                        CampaignDelivery.run_id == run_id,
                        CampaignDelivery.status.in_(("pending", "sending"))
                        if pending_status == "uncertain"
                        else CampaignDelivery.status == "pending",
                    )
                    .values(status=pending_status, error=error)
                )
            await session.flush()
            await self._refresh_campaign_counts(session, campaign_id)
            await session.commit()

    async def interrupt_campaign_run(self, campaign_id: int, run_id: int, status: str) -> None:
        async with self.database.session_factory() as session:
            run = await session.get(CampaignRun, run_id)
            if run:
                run.status = status
                run.finished_at = datetime.now(UTC)
            await session.commit()

    # -- DM flow executions --------------------------------------------

    async def create_dm_flow_execution(
        self, delivery_id: int, root_wa_message_id: str
    ) -> dict[str, Any] | None:
        if not root_wa_message_id:
            raise ValueError("Meta did not return a message ID for the flow execution")
        async with self.database.session_factory() as session:
            existing = await session.scalar(
                select(DMFlowExecution).where(DMFlowExecution.campaign_delivery_id == delivery_id)
            )
            if existing:
                return as_dict(existing)
            record = await session.execute(
                select(CampaignDelivery, CampaignRun, Campaign, CampaignRecipient)
                .join(CampaignRun, CampaignRun.id == CampaignDelivery.run_id)
                .join(Campaign, Campaign.id == CampaignRun.campaign_id)
                .join(CampaignRecipient, CampaignRecipient.id == CampaignDelivery.recipient_id)
                .where(CampaignDelivery.id == delivery_id)
                .with_for_update(of=Campaign)
            )
            row = record.first()
            if not row:
                raise ValueError("Campaign delivery was not found")
            delivery, _run, campaign, recipient = row
            if campaign.archived_at:
                raise ValueError("Archived campaigns cannot start DM flow executions")
            if not campaign.dm_flow_version_id:
                return None
            if delivery.status not in {"accepted", "sent", "delivered", "read"}:
                raise ValueError("A flow can start only after Meta accepts the campaign message")
            version = await session.get(DMFlowVersion, campaign.dm_flow_version_id)
            if not version:
                raise ValueError("The campaign flow version no longer exists")
            nodes, _outgoing = graph_indexes(version.graph)
            start = next((node for node in nodes.values() if node["type"] == "start"), None)
            if not start:
                raise ValueError("The published flow has no campaign entry")
            conversation = await session.scalar(
                select(Conversation).where(Conversation.phone.in_(phone_aliases(recipient.phone)))
            )
            variables = json.loads(json.dumps(recipient.variables or {}, default=str))
            variables.update(
                {
                    "phone": recipient.phone,
                    "name": recipient.name or variables.get("name", ""),
                    "campaign_id": campaign.id,
                    "campaign_name": campaign.name,
                }
            )
            execution = DMFlowExecution(
                flow_version_id=version.id,
                campaign_id=campaign.id,
                campaign_delivery_id=delivery.id,
                conversation_id=conversation.id if conversation else None,
                phone=recipient.phone,
                root_wa_message_id=root_wa_message_id,
                current_node_id=start["id"],
                status="processing_start",
                variables=variables,
                wake_at=datetime.now(UTC) + timedelta(minutes=1),
            )
            session.add(execution)
            try:
                await session.flush()
                session.add(
                    DMFlowExecutionEvent(
                        execution_id=execution.id,
                        event_type="execution_started",
                        node_id=start["id"],
                        details={"campaign_delivery_id": delivery.id},
                    )
                )
                await session.commit()
            except IntegrityError:
                # Immediate delivery handling and recovery can discover the same
                # accepted delivery concurrently. The unique delivery constraint
                # elects one execution; all callers should receive that winner.
                await session.rollback()
                existing = await session.scalar(
                    select(DMFlowExecution).where(
                        DMFlowExecution.campaign_delivery_id == delivery_id
                    )
                )
                if existing:
                    return as_dict(existing)
                raise
            await session.refresh(execution)
            return as_dict(execution)

    async def next_missing_dm_flow_execution(self) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = (
                await session.execute(
                    select(CampaignDelivery.id, CampaignDelivery.wa_message_id)
                    .join(CampaignRun, CampaignRun.id == CampaignDelivery.run_id)
                    .join(Campaign, Campaign.id == CampaignRun.campaign_id)
                    .outerjoin(
                        DMFlowExecution,
                        DMFlowExecution.campaign_delivery_id == CampaignDelivery.id,
                    )
                    .where(
                        Campaign.dm_flow_version_id.is_not(None),
                        CampaignDelivery.status.in_({"accepted", "sent", "delivered", "read"}),
                        CampaignDelivery.wa_message_id.is_not(None),
                        DMFlowExecution.id.is_(None),
                    )
                    .order_by(CampaignDelivery.id)
                    .limit(1)
                )
            ).first()
            if not row:
                return None
            delivery_id, wa_message_id = row
            return {"delivery_id": delivery_id, "wa_message_id": wa_message_id}

    async def get_dm_flow_execution(self, execution_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id)
            if not execution:
                return None
            version = await session.get(DMFlowVersion, execution.flow_version_id)
            flow = await session.get(DMFlow, version.flow_id) if version else None
            item = as_dict(execution)
            item["graph"] = version.graph if version else None
            item["flow_name"] = flow.name if flow else "Deleted flow"
            item["flow_version"] = version.version if version else None
            return item

    async def list_dm_flow_executions(
        self, flow_id: int | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            statement = (
                select(DMFlowExecution, DMFlowVersion, DMFlow)
                .join(DMFlowVersion, DMFlowVersion.id == DMFlowExecution.flow_version_id)
                .join(DMFlow, DMFlow.id == DMFlowVersion.flow_id)
                .order_by(DMFlowExecution.created_at.desc())
                .limit(min(max(limit, 1), 500))
            )
            if flow_id is not None:
                statement = statement.where(DMFlow.id == flow_id)
            rows = (await session.execute(statement)).all()
            return [
                {
                    **as_dict(execution),
                    "flow_name": flow.name,
                    "flow_version": version.version,
                }
                for execution, version, flow in rows
            ]

    async def dm_flow_execution_events(self, execution_id: int) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (
                await session.scalars(
                    select(DMFlowExecutionEvent)
                    .where(DMFlowExecutionEvent.execution_id == execution_id)
                    .order_by(DMFlowExecutionEvent.id)
                )
            ).all()
            return [as_dict(row) for row in rows]

    async def claim_dm_flow_inbound(
        self,
        phone: str,
        inbound_message_id: str,
        *,
        context_message_id: str | None = None,
        execution_id: int | None = None,
        conversation_id: int | None = None,
        text: str = "",
        payload: str | None = None,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            already_claimed = await session.scalar(
                select(DMFlowExecution.id).where(
                    DMFlowExecution.last_inbound_message_id == inbound_message_id
                )
            )
            if already_claimed is not None:
                return None
            if context_message_id and execution_id is None:
                execution_id = await session.scalar(
                    select(DMFlowExecution.id).where(
                        DMFlowExecution.root_wa_message_id == context_message_id
                    )
                )
                if execution_id is None:
                    context_message = await session.scalar(
                        select(Message).where(
                            Message.wa_message_id == context_message_id,
                            Message.sender == "dm_flow",
                        )
                    )
                    metadata = context_message.metadata_json if context_message else {}
                    candidate = (metadata or {}).get("dm_flow_execution_id")
                    execution_id = int(candidate) if str(candidate or "").isdigit() else None
                if execution_id is None:
                    return None
            statement = select(DMFlowExecution).where(
                DMFlowExecution.status == "waiting_reply",
                DMFlowExecution.phone.in_(phone_aliases(phone)),
            )
            if execution_id is not None:
                statement = statement.where(DMFlowExecution.id == execution_id)
            else:
                statement = statement.order_by(DMFlowExecution.updated_at.desc()).limit(1)
            execution = await session.scalar(statement.with_for_update())
            if not execution:
                return None
            if execution.last_inbound_message_id == inbound_message_id:
                return None
            variables = dict(execution.variables or {})
            variables["_pending_inbound"] = {"text": text, "payload": payload}
            execution.variables = variables
            execution.status = "processing_reply"
            execution.wake_at = datetime.now(UTC) + timedelta(minutes=1)
            execution.last_inbound_message_id = inbound_message_id
            if conversation_id:
                execution.conversation_id = conversation_id
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution.id,
                    event_type="inbound_claimed",
                    node_id=execution.current_node_id,
                    details={
                        "message_id": inbound_message_id,
                        "context_message_id": context_message_id,
                    },
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                duplicate_claim = await session.scalar(
                    select(DMFlowExecution.id).where(
                        DMFlowExecution.last_inbound_message_id == inbound_message_id
                    )
                )
                if duplicate_claim is not None:
                    return None
                raise
            return await self.get_dm_flow_execution(execution.id)

    async def claim_due_dm_flow_execution(self) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.scalar(
                select(DMFlowExecution)
                .where(
                    DMFlowExecution.status.in_(
                        {
                            "waiting_delay",
                            "waiting_reply",
                            "processing_start",
                            "processing_reply",
                            "processing_delay",
                            "processing_timeout",
                        }
                    ),
                    DMFlowExecution.wake_at.is_not(None),
                    DMFlowExecution.wake_at <= datetime.now(UTC),
                )
                .order_by(DMFlowExecution.wake_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if not execution:
                return None
            previous_status = execution.status
            resumed_from = {
                "processing_delay": "waiting_delay",
                "processing_timeout": "waiting_reply",
            }.get(previous_status, previous_status)
            execution.status = {
                "waiting_delay": "processing_delay",
                "waiting_reply": "processing_timeout",
            }.get(previous_status, previous_status)
            execution.wake_at = datetime.now(UTC) + timedelta(minutes=1)
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution.id,
                    event_type="execution_claimed",
                    node_id=execution.current_node_id,
                    details={"resumed_from": resumed_from},
                )
            )
            await session.commit()
            item = await self.get_dm_flow_execution(execution.id)
            if item:
                item["resumed_from"] = resumed_from
            return item

    async def set_dm_flow_execution_state(
        self,
        execution_id: int,
        *,
        current_node_id: str | None = None,
        status: str | None = None,
        variables: dict[str, Any] | None = None,
        wake_at: datetime | None = None,
        error: str | None = None,
        event_type: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id, with_for_update=True)
            if not execution:
                return None
            if current_node_id is not None:
                execution.current_node_id = current_node_id
            if status is not None:
                execution.status = status
            if variables is not None:
                execution.variables = json.loads(json.dumps(variables, default=str))
            execution.wake_at = wake_at
            execution.error = error
            if status in {"completed", "expired", "failed", "cancelled", "handed_off"}:
                execution.completed_at = datetime.now(UTC)
            if event_type:
                session.add(
                    DMFlowExecutionEvent(
                        execution_id=execution.id,
                        event_type=event_type,
                        node_id=current_node_id or execution.current_node_id,
                        details=json.loads(json.dumps(details or {}, default=str)),
                    )
                )
            await session.commit()
            await session.refresh(execution)
            return as_dict(execution)

    async def bind_dm_flow_conversation(self, execution_id: int, conversation_id: int) -> None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id)
            if execution:
                execution.conversation_id = conversation_id
                await session.commit()

    async def add_dm_flow_execution_event(
        self,
        execution_id: int,
        event_type: str,
        *,
        node_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        async with self.database.session_factory() as session:
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution_id,
                    event_type=event_type,
                    node_id=node_id,
                    details=json.loads(json.dumps(details or {}, default=str)),
                )
            )
            await session.commit()

    async def update_contact_from_flow(self, phone: str, field: str, value: str) -> None:
        async with self.database.session_factory() as session:
            contact = await session.scalar(
                select(Contact).where(Contact.phone.in_(phone_aliases(phone))).limit(1)
            )
            if not contact:
                raise ValueError("Flow contact was not found")
            setattr(contact, field, value or None)
            await session.commit()
