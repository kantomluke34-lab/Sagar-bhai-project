"""Persistence for WhatsApp Coexistence connections, sync webhooks, and automation settings."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .auto_reply_guard import AUTOMATION_SETTINGS_KEY, DEFAULT_AUTOMATION_SETTINGS
from .config import Settings
from .crypto import decrypt_token, encrypt_token
from .database import (
    AppSetting,
    Campaign,
    CampaignEvent,
    Contact,
    Conversation,
    Database,
    Message,
    WABAConnection,
    as_dict,
)
from .delivery_state import lock_message_receipt, phone_aliases

LOGGER = logging.getLogger(__name__)
COEXISTENCE_SYNC_WINDOW = timedelta(hours=24)
KEEPALIVE_WARNING_DAYS = 10


def _ensure_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _normalize_phone(value: Any) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) == 10 and digits[0] in "6789":
        digits = "91" + digits
    return digits if 7 <= len(digits) <= 15 else ""


def _safe_json(value: dict[str, Any] | None) -> dict[str, Any]:
    if not value:
        return {}
    return json.loads(json.dumps(value, default=str))


def sanitize_waba_connection(row_dict: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip secrets and attach computed Coexistence sync-window and keepalive health fields."""
    if row_dict is None:
        return None
    item = dict(row_dict)
    item.pop("access_token_encrypted", None)
    item.pop("access_token", None)

    now = datetime.now(UTC)
    onboarded_at = _ensure_utc(item.get("onboarded_at"))
    last_echo_at = _ensure_utc(item.get("last_echo_at"))
    connection_mode = str(item.get("connection_mode") or "coexistence")
    status = str(item.get("status") or "connected")

    sync_window_expires_at = (
        onboarded_at + COEXISTENCE_SYNC_WINDOW if onboarded_at is not None else None
    )
    sync_window_open = bool(
        connection_mode == "coexistence"
        and status in {"connected", "reconnected"}
        and onboarded_at is not None
        and (now - onboarded_at) < COEXISTENCE_SYNC_WINDOW
    )

    keepalive_anchor = last_echo_at or onboarded_at
    keepalive_days_idle = (
        max(0, int((now - keepalive_anchor).total_seconds() // 86400))
        if keepalive_anchor is not None
        else 0
    )
    keepalive_warning = bool(
        connection_mode == "coexistence"
        and status in {"connected", "reconnected"}
        and keepalive_days_idle >= KEEPALIVE_WARNING_DAYS
    )

    item["sync_window_open"] = sync_window_open
    item["sync_window_expires_at"] = sync_window_expires_at
    item["keepalive_days_idle"] = keepalive_days_idle
    item["keepalive_warning"] = keepalive_warning
    return item


class CoexistenceRepository:
    """Mixin for Meta Coexistence WABA connections, sync events, and bot automation settings."""

    database: Database

    async def get_automation_settings(
        self, env_settings: Settings | None = None
    ) -> dict[str, Any]:
        defaults = dict(DEFAULT_AUTOMATION_SETTINGS)
        if env_settings is not None:
            defaults["legacy_cam_bot_enabled"] = bool(env_settings.legacy_cam_bot_enabled)
            defaults["coexistence_auto_takeover"] = bool(env_settings.coexistence_auto_takeover)
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, AUTOMATION_SETTINGS_KEY)
            stored = dict(row.value) if row and isinstance(row.value, dict) else {}
        return {**defaults, **stored}

    async def save_automation_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        current = await self.get_automation_settings()
        cleaned: dict[str, Any] = {}
        for key, value in values.items():
            if key not in DEFAULT_AUTOMATION_SETTINGS:
                continue
            if key in {
                "legacy_cam_bot_enabled",
                "coexistence_auto_takeover",
                "auto_reply_shield_enabled",
            }:
                cleaned[key] = bool(value)
            elif key == "instant_reply_threshold_seconds":
                cleaned[key] = max(0, min(60, int(value)))
            elif key == "max_auto_replies_per_contact_per_hour":
                cleaned[key] = max(1, min(100, int(value)))
            elif key == "custom_auto_reply_phrases":
                phrases = value if isinstance(value, list) else []
                cleaned[key] = [
                    str(item).strip() for item in phrases if str(item or "").strip()
                ][:100]
            elif key == "default_reopen_template_id":
                cleaned[key] = int(value) if value not in {None, ""} else None
            elif key == "default_reopen_template_parameters":
                params = value if isinstance(value, list) else []
                cleaned[key] = [str(item) for item in params][:20]
        merged = {**current, **cleaned}
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, AUTOMATION_SETTINGS_KEY)
            if row is None:
                session.add(AppSetting(key=AUTOMATION_SETTINGS_KEY, value=merged))
            else:
                row.value = merged
            await session.commit()
        return merged

    async def upsert_waba_connection(
        self,
        *,
        business_id: str | None,
        waba_id: str,
        phone_number_id: str,
        access_token: str,
        encryption_key: str,
        connection_mode: str = "coexistence",
        display_phone_number: str | None = None,
        verified_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_waba_id = str(waba_id).strip()
        clean_phone_id = str(phone_number_id).strip()
        if not clean_waba_id or not clean_phone_id:
            raise ValueError("waba_id and phone_number_id are required")
        encrypted_token = encrypt_token(access_token, encryption_key)
        now = datetime.now(UTC)

        async with self.database.session_factory() as session:
            await session.execute(
                update(WABAConnection)
                .where(WABAConnection.is_active.is_(True))
                .values(is_active=False)
            )
            matches = list(
                (
                    await session.scalars(
                        select(WABAConnection)
                        .where(
                            or_(
                                WABAConnection.waba_id == clean_waba_id,
                                WABAConnection.phone_number_id == clean_phone_id,
                            )
                        )
                        .with_for_update()
                    )
                ).all()
            )
            row: WABAConnection | None = None
            if matches:
                row = next(
                    (
                        item
                        for item in matches
                        if item.waba_id == clean_waba_id
                        and item.phone_number_id == clean_phone_id
                    ),
                    matches[0],
                )
                for other in matches:
                    if other.id != row.id:
                        await session.delete(other)
                await session.flush()
                row.business_id = business_id or row.business_id
                row.waba_id = clean_waba_id
                row.phone_number_id = clean_phone_id
                if display_phone_number is not None:
                    row.display_phone_number = display_phone_number
                if verified_name is not None:
                    row.verified_name = verified_name
                row.access_token_encrypted = encrypted_token
                row.connection_mode = connection_mode
                row.status = "connected"
                row.onboarded_at = now
                row.contacts_sync_status = "pending"
                row.history_sync_status = "pending"
                row.is_active = True
                if metadata:
                    row.metadata_json = _safe_json({**(row.metadata_json or {}), **metadata})
            else:
                row = WABAConnection(
                    business_id=business_id,
                    waba_id=clean_waba_id,
                    phone_number_id=clean_phone_id,
                    display_phone_number=display_phone_number,
                    verified_name=verified_name,
                    access_token_encrypted=encrypted_token,
                    connection_mode=connection_mode,
                    status="connected",
                    onboarded_at=now,
                    contacts_sync_status="pending",
                    history_sync_status="pending",
                    is_active=True,
                    metadata_json=_safe_json(metadata),
                )
                session.add(row)
            await session.commit()
            await session.refresh(row)
            sanitized = sanitize_waba_connection(as_dict(row))
            assert sanitized is not None
            return sanitized

    async def get_active_waba_connection(
        self, *, include_decrypted_token: bool = False, encryption_key: str = ""
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.scalar(
                select(WABAConnection)
                .where(WABAConnection.is_active.is_(True))
                .order_by(WABAConnection.updated_at.desc(), WABAConnection.id.desc())
                .limit(1)
            )
            if row is None:
                return None
            raw = as_dict(row)
        sanitized = sanitize_waba_connection(raw)
        if sanitized is None:
            return None
        if (
            include_decrypted_token
            and encryption_key
            and raw.get("access_token_encrypted")
            and raw.get("status") not in {"disconnected", "offboarded"}
        ):
            try:
                sanitized["access_token"] = decrypt_token(
                    str(raw["access_token_encrypted"]), encryption_key
                )
            except ValueError:
                LOGGER.warning(
                    "waba_connection_token_decrypt_failed",
                    extra={"waba_connection_id": raw.get("id")},
                )
        return sanitized

    async def update_waba_connection_sync(
        self,
        waba_id_or_id: int | str,
        *,
        contacts_sync_status: str | None = None,
        history_sync_status: str | None = None,
        display_phone_number: str | None = None,
        verified_name: str | None = None,
        last_echo_at: datetime | None = None,
        last_webhook_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            if isinstance(waba_id_or_id, int):
                row = await session.get(WABAConnection, waba_id_or_id, with_for_update=True)
            else:
                key = str(waba_id_or_id or "").strip()
                if not key:
                    return None
                row = await session.scalar(
                    select(WABAConnection)
                    .where(
                        or_(
                            WABAConnection.waba_id == key,
                            WABAConnection.phone_number_id == key,
                        )
                    )
                    .order_by(WABAConnection.is_active.desc(), WABAConnection.updated_at.desc())
                    .limit(1)
                    .with_for_update()
                )
            if row is None:
                return None
            if contacts_sync_status is not None:
                row.contacts_sync_status = contacts_sync_status
            if history_sync_status is not None:
                row.history_sync_status = history_sync_status
            if display_phone_number is not None:
                row.display_phone_number = display_phone_number
            if verified_name is not None:
                row.verified_name = verified_name
            if last_echo_at is not None:
                incoming_echo = _ensure_utc(last_echo_at)
                existing_echo = _ensure_utc(row.last_echo_at)
                if incoming_echo and (existing_echo is None or incoming_echo > existing_echo):
                    row.last_echo_at = incoming_echo
            if last_webhook_at is not None:
                incoming_wh = _ensure_utc(last_webhook_at)
                existing_wh = _ensure_utc(row.last_webhook_at)
                if incoming_wh and (existing_wh is None or incoming_wh > existing_wh):
                    row.last_webhook_at = incoming_wh
            await session.commit()
            await session.refresh(row)
            return sanitize_waba_connection(as_dict(row))

    async def disconnect_active_waba_connection(
        self,
        status_value: str = "disconnected",
        reason: str | None = None,
        *,
        keep_active: bool = False,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.scalar(
                select(WABAConnection)
                .where(WABAConnection.is_active.is_(True))
                .order_by(WABAConnection.updated_at.desc(), WABAConnection.id.desc())
                .limit(1)
                .with_for_update()
            )
            if row is None:
                return None
            row.status = status_value
            if status_value == "disconnected":
                row.access_token_encrypted = None
            if not keep_active:
                row.is_active = False
            if reason:
                row.metadata_json = _safe_json(
                    {
                        **(row.metadata_json or {}),
                        "disconnect_reason": reason[:500],
                        "disconnected_at": datetime.now(UTC).isoformat(),
                    }
                )
            await session.commit()
            await session.refresh(row)
            return sanitize_waba_connection(as_dict(row))

    async def handle_account_update_event(
        self, waba_id: str, event: str, details: dict[str, Any]
    ) -> dict[str, Any] | None:
        event_name = str(event or "").strip().upper()
        if event_name not in {
            "PARTNER_APP_UNINSTALLED",
            "ACCOUNT_OFFBOARDED",
            "ACCOUNT_RECONNECTED",
        }:
            return None
        now = datetime.now(UTC)
        sanitized: dict[str, Any] | None = None

        async with self.database.session_factory() as session:
            clean_waba_id = str(waba_id or "").strip()
            if clean_waba_id:
                row = await session.scalar(
                    select(WABAConnection)
                    .where(WABAConnection.waba_id == clean_waba_id)
                    .limit(1)
                    .with_for_update()
                )
            else:
                row = await session.scalar(
                    select(WABAConnection)
                    .where(WABAConnection.is_active.is_(True))
                    .order_by(WABAConnection.updated_at.desc(), WABAConnection.id.desc())
                    .limit(1)
                    .with_for_update()
                )
            if row is not None:
                if event_name == "PARTNER_APP_UNINSTALLED":
                    row.status = "disconnected"
                    row.access_token_encrypted = None
                elif event_name == "ACCOUNT_OFFBOARDED":
                    row.status = "offboarded"
                    row.access_token_encrypted = None
                elif event_name == "ACCOUNT_RECONNECTED":
                    row.status = "reconnected"
                row.last_webhook_at = now
                row.metadata_json = _safe_json(
                    {
                        **(row.metadata_json or {}),
                        "last_account_update": {
                            "event": event_name,
                            "occurred_at": now.isoformat(),
                            "details": details,
                        },
                    }
                )
                await session.commit()
                await session.refresh(row)
                sanitized = sanitize_waba_connection(as_dict(row))

        if sanitized is not None:
            if event_name == "PARTNER_APP_UNINSTALLED":
                await self.pause_active_campaigns(
                    "WhatsApp Coexistence app was uninstalled by business"
                )
            elif event_name == "ACCOUNT_OFFBOARDED":
                await self.pause_active_campaigns(
                    "WhatsApp Business App offboarded / disconnected"
                )
        return sanitized

    async def sync_smb_app_contact(
        self, action: str, phone: str, full_name: str | None = None
    ) -> dict[str, Any] | None:
        normalized_action = str(action or "").strip().upper()
        cleaned_phone = _normalize_phone(phone)
        if not cleaned_phone:
            return None
        if normalized_action == "REMOVE":
            # Preserve CRM contact and audit history; never hard-delete from mobile app remove.
            LOGGER.info(
                "smb_app_contact_remove_ignored",
                extra={"event": "smb_app_contact_remove_ignored"},
            )
            return None
        if normalized_action not in {"ADD", "UPDATE"}:
            return None

        cleaned_name = str(full_name or "").strip()
        async with self.database.session_factory() as session:
            await lock_message_receipt(session, f"contact_sync:{cleaned_phone}")
            contact_query = (
                select(Contact)
                .where(Contact.phone.in_(phone_aliases(cleaned_phone)))
                .order_by((Contact.phone == cleaned_phone).desc(), Contact.id)
                .limit(1)
            )
            contact = await session.scalar(contact_query)
            if contact is None:
                await session.execute(
                    pg_insert(Contact)
                    .values(
                        name=cleaned_name or "WhatsApp contact",
                        phone=cleaned_phone,
                        source="whatsapp_app_sync",
                    )
                    .on_conflict_do_nothing(index_elements=[Contact.phone])
                )
                contact = await session.scalar(contact_query)
            elif cleaned_name and contact.name in {"", "WhatsApp contact"}:
                contact.name = cleaned_name
            await session.commit()
            if contact is None:
                return None
            await session.refresh(contact)
            return as_dict(contact)

    async def record_history_message(
        self,
        phone: str,
        *,
        direction: str,
        body: str,
        sender: str,
        wa_message_id: str,
        message_type: str,
        occurred_at: datetime,
        metadata: dict[str, Any],
        display_name: str = "",
    ) -> bool:
        cleaned_phone = _normalize_phone(phone)
        clean_wa_id = str(wa_message_id or "").strip()
        if not cleaned_phone or not clean_wa_id:
            return False
        event_ts = _ensure_utc(occurred_at) or datetime.now(UTC)
        msg_direction = "outbound" if direction == "outbound" else "inbound"
        msg_status = "delivered" if msg_direction == "outbound" else "received"
        cleaned_name = str(display_name or "").strip()

        async with self.database.session_factory() as session:
            await lock_message_receipt(session, f"conversation:{cleaned_phone}")
            contact_query = (
                select(Contact)
                .where(Contact.phone.in_(phone_aliases(cleaned_phone)))
                .order_by((Contact.phone == cleaned_phone).desc(), Contact.id)
                .limit(1)
            )
            contact = await session.scalar(contact_query)
            if contact is None:
                await session.execute(
                    pg_insert(Contact)
                    .values(
                        name=cleaned_name or "WhatsApp contact",
                        phone=cleaned_phone,
                        source="whatsapp_history_sync",
                    )
                    .on_conflict_do_nothing(index_elements=[Contact.phone])
                )
                contact = await session.scalar(contact_query)
            if contact is None:
                await session.rollback()
                return False
            if cleaned_name and contact.name in {"", "WhatsApp contact"}:
                contact.name = cleaned_name

            conversation = await session.scalar(
                select(Conversation).where(Conversation.contact_id == contact.id)
            )
            if conversation is None:
                conversation = Conversation(
                    contact_id=contact.id,
                    phone=cleaned_phone,
                    display_name=cleaned_name or contact.name,
                    bot_state={"stage": "welcome"},
                )
                session.add(conversation)
                await session.flush()

            inserted_id = await session.scalar(
                pg_insert(Message)
                .values(
                    conversation_id=conversation.id,
                    wa_message_id=clean_wa_id,
                    direction=msg_direction,
                    message_type=str(message_type or "text")[:40],
                    body=str(body or ""),
                    status=msg_status,
                    sender=str(sender or ("mobile_app" if msg_direction == "outbound" else "customer"))[:30],
                    metadata_json=_safe_json(
                        {**(metadata or {}), "history_sync": True, "history_backfill": True}
                    ),
                    occurred_at=event_ts,
                )
                .on_conflict_do_nothing(index_elements=[Message.wa_message_id])
                .returning(Message.id)
            )
            if inserted_id is not None:
                await session.execute(
                    update(Conversation)
                    .where(Conversation.id == conversation.id)
                    .values(
                        last_message_at=func.greatest(
                            func.coalesce(Conversation.last_message_at, event_ts),
                            event_ts,
                        )
                    )
                )
            await session.commit()
            return inserted_id is not None

    async def pause_active_campaigns(self, reason: str) -> int:
        async with self.database.session_factory() as session:
            campaigns = list(
                (
                    await session.scalars(
                        select(Campaign)
                        .where(
                            Campaign.status.in_(("scheduled", "running")),
                            Campaign.archived_at.is_(None),
                        )
                        .with_for_update()
                    )
                ).all()
            )
            for campaign in campaigns:
                old_status = campaign.status
                campaign.status = "paused"
                session.add(
                    CampaignEvent(
                        campaign_id=campaign.id,
                        action="paused",
                        actor="system:coexistence",
                        old_status=old_status,
                        new_status="paused",
                        details={"reason": str(reason or "")[:500]},
                    )
                )
            await session.commit()
            return len(campaigns)
