"""Shared WhatsApp delivery status, cooldown and recipient rules."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from .database import AppSetting, CampaignDelivery
from .waba import SENDER_THROTTLE_CODES

THROTTLE_SETTING = "waba_throttle"
RETRY_BACKOFF_MINUTES = (15, 30, 60, 120)
OUTBOUND_STATUS_RANK = {"accepted": 1, "sent": 2, "delivered": 3, "read": 4}


def receipt_advances(current: str, incoming: str) -> bool:
    if current == "failed":
        return incoming in {"delivered", "read"}
    if incoming == "failed":
        return OUTBOUND_STATUS_RANK.get(current, 0) < OUTBOUND_STATUS_RANK["delivered"]
    return OUTBOUND_STATUS_RANK.get(incoming, -1) > OUTBOUND_STATUS_RANK.get(current, 0)


async def lock_message_receipt(session: Any, message_id: str) -> None:
    # Serialize callback ingestion with registration of the same provider ID.
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"waba-receipt:{message_id}", 0)))
    )


def cooldown_until(setting: AppSetting | None) -> datetime | None:
    if setting:
        try:
            until = datetime.fromisoformat(str(setting.value.get("until")))
            return until if until.tzinfo else None
        except (TypeError, ValueError):
            pass
    return None


def retryable_delivery(delivery: CampaignDelivery) -> bool:
    error = (delivery.error or "").lower()
    return (
        delivery.status == "failed"
        and not (delivery.delivered_at or delivery.read_at)
        and delivery.meta_error_code not in {131026, 131042, 131049, 131050, 131066}
        and not any(
            phrase in error
            for phrase in (
                "undeliverable", "healthy ecosystem", "verify delivery",
                "no longer opted in", "no longer approved",
            )
        )
        and (
            not delivery.wa_message_id
            or delivery.meta_error_code is not None
            or bool(error)
        )
    )


def rate_limited_delivery(delivery: CampaignDelivery) -> bool:
    error = (delivery.error or "").lower()
    return (
        delivery.meta_error_code in SENDER_THROTTLE_CODES
        or error.startswith("[meta_throttled]")
        or "too many messages sent from this phone number" in error
    )


def campaign_outcome(counts: dict[str, int]) -> str:
    failed = counts.get("failed", 0)
    if counts.get("uncertain"):
        return "needs_review"
    if failed and failed + counts.get("skipped", 0) == sum(counts.values()):
        return "failed"
    return "completed_with_failures" if failed else "completed"


def phone_aliases(phone: str) -> list[str]:
    if len(phone) == 12 and phone.startswith("91") and phone[2] in "6789":
        return [phone, phone[2:]]
    return [phone]
