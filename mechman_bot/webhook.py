"""Meta webhook verification and event processing."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response

from .auto_reply_guard import DEFAULT_AUTOMATION_SETTINGS, detect_automated_reply
from .cam_assistant import respond
from .campaigns import normalize_phone
from .config import Settings
from .repository import CRMRepository
from .waba import WABAClient, WABAError

LOGGER = logging.getLogger(__name__)
REPLY_WINDOW = timedelta(hours=24)
MAX_WEBHOOK_BODY_BYTES = 2 * 1024 * 1024


def _event_time(value: Any) -> datetime:
    try:
        return datetime.fromtimestamp(int(value), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return datetime.now(UTC)


def _message_text(message: dict[str, Any]) -> str:
    kind = message.get("type", "")
    if kind == "text":
        return str(message.get("text", {}).get("body", ""))
    if kind == "button":
        return str(message.get("button", {}).get("text", ""))
    if kind == "interactive":
        interactive = message.get("interactive", {})
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        return str(reply.get("title") or reply.get("id") or "")
    if kind in {"image", "video", "document", "audio"}:
        return str(message.get(kind, {}).get("caption") or f"[{kind}]")
    return f"[{kind or 'unsupported'}]"


def _normalized_message(message: dict[str, Any]) -> dict[str, str | None]:
    kind = str(message.get("type", ""))
    payload = None
    if kind == "button":
        payload = str(message.get("button", {}).get("payload") or "") or None
    elif kind == "interactive":
        interactive = message.get("interactive", {})
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        payload = str(reply.get("id") or "") or None
    return {
        "id": str(message.get("id", "")),
        "type": kind or "unsupported",
        "text": _message_text(message),
        "payload": payload,
        "context_message_id": str(message.get("context", {}).get("id") or "") or None,
    }


class WebhookProcessor:
    def __init__(
        self,
        settings: Settings,
        repository: CRMRepository,
        waba: WABAClient,
        dm_flow_engine: Any | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.waba = waba
        self.dm_flow_engine = dm_flow_engine
        self._reply_ready = asyncio.Event()
        self._reply_worker: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._reply_worker is None:
            self._reply_worker = asyncio.create_task(self._run_replies(), name="whatsapp-bot-replies")

    async def stop(self) -> None:
        if self._reply_worker:
            self._reply_worker.cancel()
            try:
                await self._reply_worker
            except asyncio.CancelledError:
                pass
            self._reply_worker = None

    async def _run_replies(self) -> None:
        while True:
            self._reply_ready.clear()
            try:
                if await self.process_next_reply():
                    continue
            except Exception:
                LOGGER.exception("whatsapp_bot_reply_job_failed")
            try:
                await asyncio.wait_for(self._reply_ready.wait(), timeout=2)
            except TimeoutError:
                pass

    async def process_next_reply(self) -> bool:
        message = await self.repository.claim_bot_reply()
        if message is None:
            return False
        try:
            await self._reply(message)
        except WABAError as exc:
            await self.repository.finish_bot_reply(
                message["id"], "review" if exc.outcome_unknown else "failed", str(exc)[:500]
            )
        except Exception:
            await self.repository.finish_bot_reply(
                message["id"], "review", "Reply processing was interrupted. Verify WhatsApp before resending."
            )
            raise
        else:
            await self.repository.finish_bot_reply(message["id"], "completed")
        return True

    async def _active_ids(self) -> tuple[str, str]:
        waba_id = str(getattr(self.settings, "meta_waba_id", "") or "")
        phone_number_id = str(getattr(self.settings, "meta_phone_number_id", "") or "")
        active_info_fn = getattr(self.waba, "active_connection_info", None)
        if callable(active_info_fn):
            try:
                info = await active_info_fn()
                if isinstance(info, dict):
                    if info.get("waba_id"):
                        waba_id = str(info["waba_id"])
                    if info.get("phone_number_id"):
                        phone_number_id = str(info["phone_number_id"])
            except Exception:
                LOGGER.exception("whatsapp_active_connection_lookup_failed")
        return waba_id, phone_number_id

    async def _automation_settings(self) -> dict[str, Any]:
        getter = getattr(self.repository, "get_automation_settings", None)
        if callable(getter):
            try:
                cfg = await getter(self.settings)
                if isinstance(cfg, dict):
                    return {**DEFAULT_AUTOMATION_SETTINGS, **cfg}
            except TypeError:
                cfg = await getter()
                if isinstance(cfg, dict):
                    return {**DEFAULT_AUTOMATION_SETTINGS, **cfg}
        return {
            **DEFAULT_AUTOMATION_SETTINGS,
            "legacy_cam_bot_enabled": bool(
                getattr(self.settings, "legacy_cam_bot_enabled", False)
            ),
            "coexistence_auto_takeover": bool(
                getattr(self.settings, "coexistence_auto_takeover", True)
            ),
        }

    async def process(self, payload: dict[str, Any]) -> None:
        active_waba_id, active_phone_number_id = await self._active_ids()
        for entry in payload.get("entry", []):
            entry_waba_id = str(entry.get("id") or "")
            for change in entry.get("changes", []):
                value = change.get("value", {})
                field = change.get("field")
                if field in {
                    "user_preferences",
                    "message_template_status_update",
                    "template_category_update",
                }:
                    if entry_waba_id != active_waba_id:
                        continue
                    if field == "user_preferences":
                        for preference in value.get("user_preferences", []):
                            if (
                                preference.get("category") == "marketing_messages"
                                and preference.get("value") == "stop"
                            ):
                                await self._record_marketing_stop(
                                    preference.get("wa_id"), preference.get("timestamp")
                                )
                    else:
                        await self._process_template_update(value, entry.get("time"), field)
                    continue
                if field == "account_update":
                    if active_waba_id and entry_waba_id != active_waba_id:
                        continue
                    await self._process_account_update(value, entry_waba_id or active_waba_id)
                    continue
                sender_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
                if field == "smb_message_echoes":
                    if active_waba_id and entry_waba_id != active_waba_id:
                        continue
                    if active_phone_number_id and sender_id and sender_id != active_phone_number_id:
                        continue
                    await self._process_smb_message_echoes(value, entry_waba_id or active_waba_id)
                    continue
                if field == "smb_app_state_sync":
                    if active_waba_id and entry_waba_id != active_waba_id:
                        continue
                    if active_phone_number_id and sender_id and sender_id != active_phone_number_id:
                        continue
                    await self._process_smb_app_state_sync(value, entry_waba_id or active_waba_id)
                    continue
                if field == "history":
                    if active_waba_id and entry_waba_id != active_waba_id:
                        continue
                    if active_phone_number_id and sender_id and sender_id != active_phone_number_id:
                        continue
                    await self._process_history(value, entry_waba_id or active_waba_id)
                    continue
                if field and field != "messages":
                    continue
                if entry_waba_id and active_waba_id and entry_waba_id != active_waba_id:
                    continue
                if sender_id and active_phone_number_id and sender_id != active_phone_number_id:
                    continue
                await self._process_statuses(
                    value.get("statuses", []),
                    sender_id,
                    active_phone_number_id=active_phone_number_id,
                )
                await self._process_messages(value)

    async def _process_account_update(self, value: dict[str, Any], waba_id: str) -> None:
        event = str(value.get("event") or "").strip().upper()
        if event not in {
            "PARTNER_APP_UNINSTALLED",
            "ACCOUNT_OFFBOARDED",
            "ACCOUNT_RECONNECTED",
        }:
            return
        waba_info = value.get("waba_info") if isinstance(value.get("waba_info"), dict) else {}
        target_waba_id = str(waba_info.get("waba_id") or waba_id or "")
        if hasattr(self.repository, "handle_account_update_event"):
            await self.repository.handle_account_update_event(target_waba_id, event, value)
        if hasattr(self.waba, "invalidate_connection_cache"):
            self.waba.invalidate_connection_cache()

    async def _process_smb_message_echoes(self, value: dict[str, Any], waba_id: str) -> None:
        echoes = value.get("message_echoes") or value.get("messages") or []
        if not echoes:
            return
        automation_cfg = await self._automation_settings()
        auto_takeover = bool(automation_cfg.get("coexistence_auto_takeover", True))
        sender_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
        sync_target = waba_id or sender_id
        latest_echo_at: datetime | None = None

        for echo in echoes:
            if not isinstance(echo, dict):
                continue
            phone = normalize_phone(echo.get("to") or "")
            wa_id = str(echo.get("id") or "")
            if not phone or not wa_id:
                continue
            conversation = await self.repository.upsert_conversation(phone, "")
            timestamp = _event_time(echo.get("timestamp"))
            if latest_echo_at is None or timestamp > latest_echo_at:
                latest_echo_at = timestamp
            body = _message_text(echo)
            inserted = await self.repository.add_message(
                conversation["id"],
                direction="outbound",
                body=body,
                sender="mobile_app",
                wa_message_id=wa_id,
                message_type=str(echo.get("type") or "text"),
                status="sent",
                metadata={**echo, "mobile_echo": True},
                occurred_at=timestamp,
                queue_bot_reply=False,
            )
            if inserted and auto_takeover:
                if hasattr(self.repository, "set_takeover"):
                    await self.repository.set_takeover(conversation["id"], True)
                if hasattr(self.repository, "pause_active_dm_flows_for_conversation"):
                    await self.repository.pause_active_dm_flows_for_conversation(
                        conversation["id"], phone, reason="mobile_app_echo"
                    )

        if (
            sync_target
            and latest_echo_at is not None
            and hasattr(self.repository, "update_waba_connection_sync")
        ):
            await self.repository.update_waba_connection_sync(
                sync_target,
                last_echo_at=latest_echo_at,
                last_webhook_at=datetime.now(UTC),
            )

    async def _process_smb_app_state_sync(self, value: dict[str, Any], waba_id: str) -> None:
        items = value.get("state_sync") or []
        sender_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
        sync_target = waba_id or sender_id

        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "").strip().lower() != "contact":
                continue
            action = str(item.get("action") or "").strip().lower()
            if action not in {"add", "update", "remove"}:
                continue
            contact_data = item.get("contact") if isinstance(item.get("contact"), dict) else {}
            phone_raw = str(contact_data.get("phone_number") or contact_data.get("phone") or "")
            full_name = str(contact_data.get("full_name") or "").strip()
            if not full_name:
                full_name = " ".join(
                    part
                    for part in (
                        str(contact_data.get("first_name") or "").strip(),
                        str(contact_data.get("last_name") or "").strip(),
                    )
                    if part
                )
            if hasattr(self.repository, "sync_smb_app_contact"):
                await self.repository.sync_smb_app_contact(action, phone_raw, full_name or None)

        if sync_target and hasattr(self.repository, "update_waba_connection_sync"):
            await self.repository.update_waba_connection_sync(
                sync_target,
                contacts_sync_status="completed",
                last_webhook_at=datetime.now(UTC),
            )

    async def _process_history(self, value: dict[str, Any], waba_id: str) -> None:
        metadata_obj = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
        sender_id = str(metadata_obj.get("phone_number_id") or "")
        business_phone = normalize_phone(metadata_obj.get("display_phone_number") or "")
        sync_target = waba_id or sender_id

        chunks: list[dict[str, Any]] = [
            chunk for chunk in (value.get("history") or []) if isinstance(chunk, dict)
        ]
        history_data = value.get("history_data")
        if isinstance(history_data, dict):
            conversations = history_data.get("conversations") or []
            if conversations:
                chunks.append(
                    {
                        "metadata": history_data.get("metadata") or {},
                        "threads": conversations,
                    }
                )

        progress_values: list[int] = []
        saw_errors = False
        declined = False
        processed_threads = 0

        for chunk in chunks:
            errors = chunk.get("errors") or []
            if errors:
                saw_errors = True
                for err in errors:
                    if isinstance(err, dict) and err.get("code") == 2593109:
                        declined = True
            chunk_meta = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
            raw_progress = chunk_meta.get("progress")
            if raw_progress is not None:
                try:
                    progress_values.append(int(raw_progress))
                except (TypeError, ValueError):
                    pass

            threads = chunk.get("threads") or chunk.get("conversations") or []
            for thread in threads:
                if not isinstance(thread, dict):
                    continue
                processed_threads += 1
                thread_id = normalize_phone(
                    thread.get("id") or thread.get("phone") or thread.get("wa_id") or ""
                )
                display_name = str(
                    thread.get("name") or thread.get("display_name") or ""
                ).strip()
                for msg in thread.get("messages") or []:
                    if not isinstance(msg, dict):
                        continue
                    wa_id = str(msg.get("id") or "")
                    if not wa_id:
                        continue
                    history_ctx = (
                        msg.get("history_context")
                        if isinstance(msg.get("history_context"), dict)
                        else {}
                    )
                    from_phone = normalize_phone(msg.get("from") or "")
                    to_phone = normalize_phone(msg.get("to") or "")
                    if history_ctx.get("from_me") is not None:
                        is_outbound = bool(history_ctx["from_me"])
                    elif msg.get("from_me") is not None:
                        is_outbound = bool(msg["from_me"])
                    elif business_phone and from_phone == business_phone:
                        is_outbound = True
                    elif thread_id and to_phone == thread_id and from_phone != thread_id:
                        is_outbound = True
                    else:
                        is_outbound = False

                    phone = thread_id or (to_phone if is_outbound else from_phone)
                    if not phone:
                        continue
                    if hasattr(self.repository, "record_history_message"):
                        await self.repository.record_history_message(
                            phone,
                            direction="outbound" if is_outbound else "inbound",
                            body=_message_text(msg),
                            sender="mobile_app" if is_outbound else "customer",
                            wa_message_id=wa_id,
                            message_type=str(msg.get("type") or "text"),
                            occurred_at=_event_time(msg.get("timestamp")),
                            metadata=msg,
                            display_name=display_name,
                        )

        if declined:
            history_sync_status = "declined"
        elif saw_errors and processed_threads == 0:
            history_sync_status = "failed"
        elif (progress_values and max(progress_values) >= 100) or (
            not progress_values and processed_threads > 0
        ):
            history_sync_status = "completed"
        else:
            history_sync_status = "syncing"

        if sync_target and hasattr(self.repository, "update_waba_connection_sync"):
            await self.repository.update_waba_connection_sync(
                sync_target,
                history_sync_status=history_sync_status,
                last_webhook_at=datetime.now(UTC),
            )

    async def _record_marketing_stop(self, phone: Any, timestamp: Any) -> None:
        normalized = normalize_phone(phone)
        if normalized:
            await self.repository.record_whatsapp_marketing_stop(normalized, _event_time(timestamp))

    async def _process_template_update(self, value: dict, timestamp: Any, field: str) -> None:
        meta_id = str(value.get("message_template_id") or "")
        if not meta_id.isascii() or not meta_id.isdecimal() or len(meta_id) > 100:
            return
        if field == "template_category_update":
            # Require an authoritative sync before dispatch under a new category.
            await self.repository.apply_template_status(
                meta_id, "PENDING", "Template category changed. Sync with Meta.", _event_time(timestamp)
            )
            return
        state = str(value.get("event") or "").upper()
        if state in {"APPROVED", "REJECTED", "PAUSED", "DISABLED", "PENDING", "DELETED", "FLAGGED", "PENDING_DELETION"}:
            reason = str(value.get("reason") or "")[:2000].strip()
            await self.repository.apply_template_status(
                meta_id, state, reason if reason and reason.upper() != "NONE" else None,
                _event_time(timestamp),
            )

    async def _process_statuses(
        self,
        statuses: list[dict[str, Any]],
        sender_id: str = "",
        *,
        active_phone_number_id: str | None = None,
    ) -> None:
        expected_phone_id = (
            active_phone_number_id
            if active_phone_number_id is not None
            else (await self._active_ids())[1]
        )
        for status in statuses:
            if status.get("id") and status.get("status"):
                errors = status.get("errors") or []
                first_error = errors[0] if errors else {}
                detail = first_error.get("error_data", {}).get("details")
                error = detail or first_error.get("message") or first_error.get("title")
                error_code = int(first_error["code"]) if first_error.get("code") is not None else None
                recipient_id = str(status.get("recipient_id") or "")
                timestamp = str(status.get("timestamp") or "")
                if (
                    status["status"] == "failed"
                    and error_code == 131050
                    and sender_id == expected_phone_id
                ):
                    await self._record_marketing_stop(recipient_id, timestamp)
                if (
                    status["status"] == "failed"
                    and error_code == 131056
                    and sender_id and sender_id == expected_phone_id
                    and recipient_id.isascii() and recipient_id.isdecimal()
                    and 7 <= len(recipient_id) <= 15
                    and timestamp.isascii() and timestamp.isdecimal() and len(timestamp) <= 10
                ):
                    await self.waba.record_pair_throttle(
                        recipient_id, occurred_at=datetime.fromtimestamp(int(timestamp), UTC)
                    )
                if (
                    status["status"] == "failed"
                    and error_code in {131049, 131066}
                    and sender_id and sender_id == expected_phone_id
                    and recipient_id.isascii() and recipient_id.isdecimal()
                    and 7 <= len(recipient_id) <= 15
                    and hasattr(self.waba, "record_marketing_cap")
                ):
                    occurred = (
                        datetime.fromtimestamp(int(timestamp), UTC)
                        if timestamp.isascii() and timestamp.isdecimal() and len(timestamp) <= 10
                        else None
                    )
                    cooldown_hours = 24
                    if hasattr(self.repository, "get_rate_limit_settings"):
                        rl_cfg = await self.repository.get_rate_limit_settings()
                        cooldown_hours = int(rl_cfg.get("marketing_cap_cooldown_hours") or 24)
                    await self.waba.record_marketing_cap(
                        recipient_id, cooldown_hours=cooldown_hours, occurred_at=occurred
                    )
                callback = str(status.get("biz_opaque_callback_data") or "")
                delivery_key = callback.removeprefix("campaign-delivery:")
                campaign_fields = {}
                if (
                    callback != delivery_key
                    and len(delivery_key) <= 10
                    and delivery_key.isascii()
                    and delivery_key.isdecimal()
                ):
                    delivery_id = int(delivery_key)
                    if 0 < delivery_id <= 2147483647:
                        campaign_fields["campaign_delivery_id"] = delivery_id
                if isinstance(status.get("pricing"), dict):
                    campaign_fields["pricing"] = status["pricing"]
                await self.repository.update_message_status(
                    str(status["id"]),
                    str(status["status"]),
                    str(error) if error else None,
                    error_code,
                    int(first_error["error_subcode"])
                    if first_error.get("error_subcode") is not None
                    else None,
                    **campaign_fields,
                )

    async def _process_messages(self, value: dict[str, Any]) -> None:
        contacts = {
            str(item.get("wa_id", "")): str(item.get("profile", {}).get("name", ""))
            for item in value.get("contacts", [])
        }
        messages = value.get("messages", [])
        if not messages:
            return
        automation_cfg = await self._automation_settings()
        max_per_hour = int(automation_cfg.get("max_auto_replies_per_contact_per_hour", 6) or 0)

        for message in messages:
            phone = normalize_phone(message.get("from", ""))
            if not phone or not message.get("id"):
                continue
            conversation = await self.repository.upsert_conversation(phone, contacts.get(phone, ""))
            timestamp = _event_time(message.get("timestamp"))
            normalized = _normalized_message(message)
            body = str(normalized["text"] or "")
            msg_type = str(message.get("type", "text"))
            is_stop = msg_type == "text" and body.strip().casefold() in {
                "stop", "unsubscribe", "stop marketing",
            }
            if is_stop:
                await self._record_marketing_stop(phone, message.get("timestamp"))

            seconds_since_last_outbound: float | None = None
            if hasattr(self.repository, "last_outbound_message_at"):
                last_outbound = await self.repository.last_outbound_message_at(conversation["id"])
                if isinstance(last_outbound, datetime):
                    if last_outbound.tzinfo is None:
                        last_outbound = last_outbound.replace(tzinfo=UTC)
                    seconds_since_last_outbound = (timestamp - last_outbound).total_seconds()

            suspected_auto_reply, auto_reply_reason = detect_automated_reply(
                body,
                message_type=msg_type,
                seconds_since_last_outbound=seconds_since_last_outbound,
                settings_cfg=automation_cfg,
            )

            circuit_breaker_tripped = False
            if (
                not is_stop
                and not suspected_auto_reply
                and not conversation.get("is_taken_over")
                and max_per_hour > 0
                and hasattr(self.repository, "count_recent_automated_replies")
            ):
                recent_auto = await self.repository.count_recent_automated_replies(
                    conversation["id"], window_minutes=60
                )
                if isinstance(recent_auto, int) and recent_auto >= max_per_hour:
                    circuit_breaker_tripped = True

            if suspected_auto_reply:
                metadata_payload: dict[str, Any] = {
                    **message,
                    "suspected_auto_reply": True,
                    "auto_reply_reason": auto_reply_reason,
                }
            elif circuit_breaker_tripped:
                metadata_payload = {
                    **message,
                    "auto_reply_circuit_breaker": True,
                }
            else:
                metadata_payload = message

            queue_reply = (
                not is_stop
                and not conversation.get("is_taken_over")
                and not suspected_auto_reply
                and not circuit_breaker_tripped
            )
            inserted = await self.repository.add_message(
                conversation["id"],
                direction="inbound",
                body=body,
                sender="customer",
                wa_message_id=str(normalized["id"]),
                message_type=msg_type,
                status="received",
                metadata=metadata_payload,
                occurred_at=timestamp,
                queue_bot_reply=queue_reply,
            )
            if inserted and queue_reply:
                self._reply_ready.set()

    async def _reply(self, message: dict[str, Any]) -> None:
        conversation_id = message["conversation_id"]
        conversation = await self.repository.get_conversation(conversation_id)
        if not conversation or conversation.get("is_taken_over"):
            return
        if message["occurred_at"] <= datetime.now(UTC) - REPLY_WINDOW:
            return
        phone = conversation["phone"]
        normalized = _normalized_message(message["metadata_json"])
        body = message["body"]

        if self.dm_flow_engine:
            flow_kwargs: dict[str, Any] = {
                "phone": phone,
                "conversation_id": conversation_id,
                "message_id": message["wa_message_id"],
                "text": body,
                "payload": normalized["payload"],
                "context_message_id": normalized["context_message_id"],
            }
            try:
                sig = inspect.signature(self.dm_flow_engine.handle_inbound)
                if "is_first_inbound" in sig.parameters:
                    is_first_inbound = False
                    if (
                        hasattr(self.repository, "has_prior_inbound_message")
                        and message.get("id") is not None
                    ):
                        has_prior = await self.repository.has_prior_inbound_message(
                            conversation_id, int(message["id"])
                        )
                        if isinstance(has_prior, bool):
                            is_first_inbound = not has_prior
                    elif hasattr(self.repository, "count_inbound_messages"):
                        inbound_count = await self.repository.count_inbound_messages(
                            conversation_id
                        )
                        if isinstance(inbound_count, int):
                            is_first_inbound = inbound_count <= 1
                    flow_kwargs["is_first_inbound"] = is_first_inbound
            except (TypeError, ValueError):
                pass
            if await self.dm_flow_engine.handle_inbound(**flow_kwargs):
                return

        automation_cfg = await self._automation_settings()
        if not automation_cfg.get("legacy_cam_bot_enabled", False):
            return

        reply = respond(
            conversation.get("bot_state"), body,
            booking_url=self.settings.public_booking_url,
            display_name=conversation.get("display_name") or "",
        )

        async def automated_reply_allowed() -> bool:
            current = await self.repository.get_conversation(conversation_id)
            return bool(
                current and not current.get("is_taken_over")
                and message["occurred_at"] > datetime.now(UTC) - REPLY_WINDOW
            )

        for index, outbound in enumerate(reply.messages):
            try:
                wa_id = await self.waba.send_text(phone, outbound, before_send=automated_reply_allowed)
                if wa_id is None:
                    return
                if not wa_id:
                    raise WABAError("Meta did not return a message ID", outcome_unknown=True)
                await self.repository.add_message(
                    conversation_id, direction="outbound", body=outbound, sender="bot",
                    wa_message_id=wa_id, status="accepted",
                    bot_state=reply.state if index == len(reply.messages) - 1 else None,
                )
                if hasattr(self.repository, "record_outbound_billing_event"):
                    await self.repository.record_outbound_billing_event(
                        wa_id, source="bot", category="service", billable=False, status="accepted"
                    )
            except WABAError as exc:
                await self.repository.add_message(
                    conversation_id, direction="outbound", body=outbound, sender="bot",
                    status="uncertain" if exc.outcome_unknown else "failed",
                    metadata={"error": str(exc)[:500]},
                )
                raise


def build_webhook_router(
    settings: Settings, processor: WebhookProcessor, waba: WABAClient
) -> APIRouter:
    router = APIRouter(prefix="/webhook", tags=["waba-webhook"])

    @router.get("")
    async def verify_webhook(
        mode: str = Query("", alias="hub.mode"),
        verify_token: str = Query("", alias="hub.verify_token"),
        challenge: str = Query("", alias="hub.challenge"),
    ) -> Response:
        if mode != "subscribe" or not settings.meta_webhook_verify_token:
            raise HTTPException(status_code=403, detail="Webhook verification is not configured")
        if not hmac.compare_digest(verify_token, settings.meta_webhook_verify_token):
            raise HTTPException(status_code=403, detail="Invalid verification token")
        return Response(content=challenge, media_type="text/plain")

    @router.post("")
    async def receive_webhook(request: Request) -> dict[str, str]:
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_WEBHOOK_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Webhook payload is too large")
            chunks.append(chunk)
        body = b"".join(chunks)
        if not waba.validate_signature(
            body,
            request.headers.get("X-Hub-Signature-256"),
            col_signature=request.headers.get("X-COL-Signature-256"),
        ):
            raise HTTPException(status_code=401, detail="Invalid webhook signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid webhook JSON payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")
        # Acknowledge only after the inbound message and its reply job are durable.
        await processor.process(payload)
        return {"status": "accepted"}

    return router
