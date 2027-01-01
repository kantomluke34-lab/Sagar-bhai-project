"""WhatsApp message counter, cost tracking, and 6-hour Meta billing synchronization."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .config import Settings
from .database import (
    AppSetting,
    BillingRecharge,
    CampaignDelivery,
    Database,
    Message,
    NotificationDelivery,
    WabaBillingEvent,
    as_dict,
)
from .delivery_state import OUTBOUND_STATUS_RANK, receipt_advances
from .waba import WABAClient, WABAError

LOGGER = logging.getLogger(__name__)

BILLING_CONFIG_KEY = "billing_config"
BILLING_SYNC_KEY = "billing_sync"
BILLING_CATEGORIES = ("marketing", "utility", "authentication", "service")
# Hardcoded official Meta WhatsApp India rates (INR). Not user-configurable in Settings;
# direct Meta pricing_analytics values always take precedence when synced.
META_INDIA_OFFICIAL_RATES: dict[str, float] = {
    "marketing": 0.88,
    "utility": 0.125,
    "authentication": 0.125,
    "service": 0.0,
}
DEFAULT_BILLING_CONFIG: dict[str, Any] = {
    "currency": "INR",
    "low_balance_threshold": 500.0,
    "poll_interval_hours": 6,
    "rates": dict(META_INDIA_OFFICIAL_RATES),
    "counter_reset_at": None,
}
DEFAULT_BILLING_SYNC: dict[str, Any] = {
    "mode": "unconfigured",
    "last_synced_at": None,
    "next_sync_at": None,
    "last_error": None,
    "meta_credit_available": None,
    "meta_credit_balance": None,
    "meta_credit_max_balance": None,
    "meta_credit_currency": "INR",
    "meta_analytics_window_start": None,
    "meta_analytics_window_end": None,
    "meta_analytics_total_volume": 0,
    "meta_analytics_billable_volume": 0,
    "meta_analytics_total_cost": 0.0,
    "meta_analytics_by_category": {},
    "payment_blocked_131042_at": None,
    "payment_blocked_error": None,
}


def _normalize_category(value: str | None) -> str:
    lowered = str(value or "").strip().lower()
    if lowered in BILLING_CATEGORIES:
        return lowered
    if lowered in {"business_initiated", "referral_conversion"}:
        return "marketing"
    if lowered in {"user_initiated"}:
        return "service"
    return "unknown"


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def _rate_for_category(rates: dict[str, Any], category: str, billable: bool | None) -> float:
    if billable is False:
        return 0.0
    if category in rates:
        try:
            return max(0.0, float(rates[category]))
        except (TypeError, ValueError):
            return 0.0
    # When category is still unknown prior to webhook receipt, fall back to utility rate.
    try:
        return max(0.0, float(rates.get("utility", 0.0)))
    except (TypeError, ValueError):
        return 0.0


class BillingRepository:
    """Billing, outbound message counter, and recharge ledger persistence."""

    database: Database

    async def get_billing_config(self) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, BILLING_CONFIG_KEY)
            stored = dict(row.value) if row and isinstance(row.value, dict) else {}
        merged = {
            **DEFAULT_BILLING_CONFIG,
            **{k: v for k, v in stored.items() if k not in {"rates", "currency"}},
            "currency": "INR",
            "rates": dict(META_INDIA_OFFICIAL_RATES),
        }
        return merged

    async def save_billing_config(self, values: dict[str, Any]) -> dict[str, Any]:
        current = await self.get_billing_config()
        updated = {
            **current,
            **{k: v for k, v in values.items() if k not in {"rates", "currency"}},
            "currency": "INR",
            "rates": dict(META_INDIA_OFFICIAL_RATES),
        }
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, BILLING_CONFIG_KEY)
            if row is None:
                session.add(AppSetting(key=BILLING_CONFIG_KEY, value=updated))
            else:
                row.value = updated
            await session.commit()
        return updated

    async def reset_billing_counter(self) -> dict[str, Any]:
        return await self.save_billing_config({"counter_reset_at": datetime.now(UTC).isoformat()})

    async def get_billing_sync_state(self) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            row = await session.get(AppSetting, BILLING_SYNC_KEY)
            stored = dict(row.value) if row and isinstance(row.value, dict) else {}
        return {**DEFAULT_BILLING_SYNC, **stored}

    async def save_billing_sync_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            await session.execute(
                pg_insert(AppSetting)
                .values(key=BILLING_SYNC_KEY, value=DEFAULT_BILLING_SYNC)
                .on_conflict_do_nothing(index_elements=[AppSetting.key])
            )
            row = await session.get(AppSetting, BILLING_SYNC_KEY, with_for_update=True)
            merged = {**DEFAULT_BILLING_SYNC, **(row.value or {}), **patch}
            row.value = merged
            await session.commit()
            return merged

    async def record_payment_blocked(
        self, error_message: str, *, occurred_at: datetime | None = None
    ) -> None:
        when = (occurred_at or datetime.now(UTC)).isoformat()
        await self.save_billing_sync_state(
            {
                "payment_blocked_131042_at": when,
                "payment_blocked_error": str(error_message or "Insufficient Meta WhatsApp balance")[:500],
            }
        )

    async def record_billing_recharge(
        self,
        amount: float,
        entry_type: str,
        note: str,
        recorded_by: str,
        currency: str = "INR",
    ) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            entry = BillingRecharge(
                amount=round(float(amount), 2),
                entry_type=entry_type,
                currency=currency,
                note=note.strip()[:500],
                recorded_by=recorded_by,
            )
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            result = as_dict(entry)
        # Clear any previous 131042 payment block once the operator records funds or reconciles balance.
        if amount > 0:
            await self.save_billing_sync_state(
                {"payment_blocked_131042_at": None, "payment_blocked_error": None}
            )
        return result

    async def record_outbound_billing_event(
        self,
        wa_message_id: str | None,
        *,
        source: str,
        category: str | None = None,
        status: str = "accepted",
        billable: bool | None = None,
        pricing_model: str | None = None,
        meta_error_code: int | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        if not wa_message_id or len(wa_message_id) > 200:
            return
        normalized_category = _normalize_category(category)
        when = occurred_at or datetime.now(UTC)
        async with self.database.session_factory() as session:
            existing = await session.get(WabaBillingEvent, wa_message_id, with_for_update=True)
            if existing is None:
                session.add(
                    WabaBillingEvent(
                        wa_message_id=wa_message_id,
                        source=source[:30],
                        category=normalized_category,
                        billable=billable,
                        pricing_model=pricing_model[:30] if pricing_model else None,
                        status=status[:30],
                        meta_error_code=meta_error_code,
                        occurred_at=when,
                    )
                )
            else:
                if existing.source in {"unknown", "webhook"} and source not in {"unknown", "webhook"}:
                    existing.source = source[:30]
                if normalized_category != "unknown" and (
                    existing.category == "unknown" or source == "webhook"
                ):
                    existing.category = normalized_category
                if billable is not None:
                    existing.billable = billable
                if pricing_model:
                    existing.pricing_model = pricing_model[:30]
                if receipt_advances(existing.status, status):
                    existing.status = status[:30]
                if meta_error_code is not None:
                    existing.meta_error_code = meta_error_code
            await session.commit()

    async def latest_balance_checkpoint(self) -> tuple[datetime | None, float, list[dict[str, Any]]]:
        """Return (checkpoint_start_at, total_funded_since_checkpoint, recent_recharges)."""
        async with self.database.session_factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(BillingRecharge).order_by(
                            BillingRecharge.recorded_at.desc(), BillingRecharge.id.desc()
                        ).limit(200)
                    )
                ).all()
            )
        if not rows:
            return None, 0.0, []
        recent = [as_dict(row) for row in rows[:20]]
        chronological = list(reversed(rows))
        last_set_index = -1
        for idx, row in enumerate(chronological):
            if row.entry_type == "balance_set":
                last_set_index = idx
        if last_set_index >= 0:
            checkpoint_row = chronological[last_set_index]
            checkpoint_at = checkpoint_row.recorded_at
            funded = float(checkpoint_row.amount) + sum(
                float(item.amount)
                for item in chronological[last_set_index + 1 :]
                if item.entry_type == "recharge"
            )
        else:
            checkpoint_at = chronological[0].recorded_at
            funded = sum(float(item.amount) for item in chronological if item.entry_type == "recharge")
        return checkpoint_at, round(funded, 4), recent

    async def _legacy_outbound_counts(
        self, session: Any, since: datetime | None
    ) -> dict[str, int]:
        """Count pre-upgrade outbound messages that have a wa_message_id not yet in waba_billing_events."""
        sent_statuses = tuple(OUTBOUND_STATUS_RANK.keys())
        tracked_ids = select(WabaBillingEvent.wa_message_id)

        msg_stmt = select(
            Message.wa_message_id.label("wa_id"),
            Message.status.label("status"),
        ).where(
            Message.direction == "outbound",
            Message.sender != "mobile_app",
            Message.wa_message_id.is_not(None),
            Message.status.in_(sent_statuses),
            ~Message.wa_message_id.in_(tracked_ids),
        )
        camp_stmt = select(
            CampaignDelivery.wa_message_id.label("wa_id"),
            CampaignDelivery.status.label("status"),
        ).where(
            CampaignDelivery.wa_message_id.is_not(None),
            CampaignDelivery.status.in_(sent_statuses),
            ~CampaignDelivery.wa_message_id.in_(tracked_ids),
        )
        notif_stmt = select(
            NotificationDelivery.wa_message_id.label("wa_id"),
            NotificationDelivery.status.label("status"),
        ).where(
            NotificationDelivery.wa_message_id.is_not(None),
            NotificationDelivery.status.in_(sent_statuses),
            ~NotificationDelivery.wa_message_id.in_(tracked_ids),
        )
        if since is not None:
            msg_stmt = msg_stmt.where(Message.occurred_at >= since)
            camp_stmt = camp_stmt.where(CampaignDelivery.accepted_at >= since)
            notif_stmt = notif_stmt.where(NotificationDelivery.sent_at >= since)

        unioned = msg_stmt.union(camp_stmt, notif_stmt).subquery()
        rows = (
            await session.execute(
                select(unioned.c.wa_id, unioned.c.status)
            )
        ).all()
        dedup: dict[str, str] = {}
        for wa_id, status in rows:
            current = dedup.get(wa_id)
            if current is None or OUTBOUND_STATUS_RANK.get(status, 0) > OUTBOUND_STATUS_RANK.get(current, 0):
                dedup[wa_id] = status
        counts = {"sent": len(dedup), "delivered": 0, "read": 0}
        for status in dedup.values():
            if status in {"delivered", "read"}:
                counts["delivered"] += 1
            if status == "read":
                counts["read"] += 1
        return counts

    async def billing_summary(self, settings: Settings) -> dict[str, Any]:
        config = await self.get_billing_config()
        sync_state = await self.get_billing_sync_state()
        checkpoint_at, funded_total, recent_recharges = await self.latest_balance_checkpoint()
        rates = config["rates"]
        currency = str(config.get("currency") or "INR")
        threshold = float(config.get("low_balance_threshold") or 0.0)
        reset_at = _parse_iso(config.get("counter_reset_at"))
        now = datetime.now(UTC)

        async with self.database.session_factory() as session:
            stmt = select(WabaBillingEvent)
            if reset_at is not None:
                stmt = stmt.where(WabaBillingEvent.occurred_at >= reset_at)
            events = list((await session.scalars(stmt)).all())
            legacy = await self._legacy_outbound_counts(session, reset_at)

            spend_events: list[WabaBillingEvent] = []
            if checkpoint_at is not None:
                spend_events = list(
                    (
                        await session.scalars(
                            select(WabaBillingEvent).where(
                                WabaBillingEvent.occurred_at >= checkpoint_at
                            )
                        )
                    ).all()
                )

            seven_days_ago = now - timedelta(days=7)
            recent_7d = list(
                (
                    await session.scalars(
                        select(WabaBillingEvent).where(
                            WabaBillingEvent.occurred_at >= seven_days_ago
                        )
                    )
                ).all()
            )

        sent_statuses = set(OUTBOUND_STATUS_RANK.keys())
        total_sent = legacy["sent"]
        delivered_count = legacy["delivered"]
        read_count = legacy["read"]
        failed_count = 0
        billable_count = 0
        free_service_count = 0
        local_estimated_cost = 0.0
        by_source: dict[str, int] = {}
        by_category: dict[str, dict[str, Any]] = {
            cat: {
                "category": cat,
                "count": 0,
                "rate": float(rates.get(cat, 0.0)),
                "cost": 0.0,
                "source": "meta_official_default",
            }
            for cat in BILLING_CATEGORIES
        }
        if legacy["sent"]:
            by_source["historical"] = legacy["sent"]

        for event in events:
            if event.status == "failed":
                failed_count += 1
                continue
            if event.status not in sent_statuses:
                continue
            total_sent += 1
            if event.status in {"delivered", "read"}:
                delivered_count += 1
            if event.status == "read":
                read_count += 1
            by_source[event.source] = by_source.get(event.source, 0) + 1
            cat = event.category if event.category in by_category else "utility"
            rate = _rate_for_category(rates, event.category, event.billable)
            if event.billable is False or (event.billable is None and event.category == "service"):
                free_service_count += 1
                cost = 0.0
            else:
                billable_count += 1
                cost = rate
            local_estimated_cost += cost
            by_category[cat]["count"] += 1
            by_category[cat]["cost"] = round(by_category[cat]["cost"] + cost, 4)

        local_estimated_cost = round(local_estimated_cost, 4)
        meta_synced_cost = round(float(sync_state.get("meta_analytics_total_cost") or 0.0), 4)
        meta_synced_volume = int(sync_state.get("meta_analytics_total_volume") or 0)
        meta_by_cat = sync_state.get("meta_analytics_by_category") or {}
        if isinstance(meta_by_cat, dict):
            for cat_key, meta_bucket in meta_by_cat.items():
                norm_cat = _normalize_category(cat_key)
                if norm_cat not in by_category or not isinstance(meta_bucket, dict):
                    continue
                meta_vol = int(meta_bucket.get("volume") or 0)
                meta_cost = round(float(meta_bucket.get("cost") or 0.0), 4)
                if meta_vol > 0:
                    by_category[norm_cat]["count"] = max(by_category[norm_cat]["count"], meta_vol)
                    by_category[norm_cat]["cost"] = meta_cost
                    by_category[norm_cat]["rate"] = round(meta_cost / meta_vol, 4)
                    by_category[norm_cat]["source"] = "meta_direct"
        # Prefer authoritative Meta cost when Meta has reported spend for the active window.
        analytics_start = _parse_iso(sync_state.get("meta_analytics_window_start"))
        analytics_end = _parse_iso(sync_state.get("meta_analytics_window_end"))
        use_meta_cost = (
            meta_synced_cost > 0
            and (reset_at is None or (analytics_start is not None and analytics_start >= reset_at - timedelta(minutes=5)))
        )
        post_sync_local_cost = 0.0
        if use_meta_cost and analytics_end is not None:
            for event in events:
                if event.status in sent_statuses and event.occurred_at > analytics_end:
                    post_sync_local_cost += _rate_for_category(rates, event.category, event.billable)

        total_cost = round(meta_synced_cost + post_sync_local_cost, 4) if use_meta_cost else local_estimated_cost
        effective_sent = max(total_sent, meta_synced_volume) if use_meta_cost else total_sent
        cost_per_message = round(total_cost / effective_sent, 4) if effective_sent > 0 else 0.0
        cost_per_billable = round(total_cost / billable_count, 4) if billable_count > 0 else 0.0

        # Compute available balance from Meta credit line or prepaid ledger + Meta pricing_analytics sync.
        available_balance: float | None = None
        balance_source = "uninitialized"
        spend_since_checkpoint = 0.0
        if sync_state.get("mode") == "extended_credit" and sync_state.get("meta_credit_available") is not None:
            available_balance = round(float(sync_state["meta_credit_available"]), 2)
            balance_source = "meta_credit_line"
        elif checkpoint_at is not None:
            local_since_checkpoint = sum(
                _rate_for_category(rates, event.category, event.billable)
                for event in spend_events
                if event.status in sent_statuses
            )
            if (
                meta_synced_cost > 0
                and analytics_start is not None
                and abs((analytics_start - checkpoint_at).total_seconds()) < 86400
            ):
                tail_local = (
                    sum(
                        _rate_for_category(rates, event.category, event.billable)
                        for event in spend_events
                        if event.status in sent_statuses
                        and analytics_end is not None
                        and event.occurred_at > analytics_end
                    )
                    if analytics_end is not None
                    else 0.0
                )
                spend_since_checkpoint = round(meta_synced_cost + tail_local, 4)
                balance_source = "meta_pricing_sync"
            else:
                spend_since_checkpoint = round(local_since_checkpoint, 4)
                balance_source = (
                    "meta_pricing_sync" if sync_state.get("last_synced_at") else "local_ledger"
                )
            available_balance = round(max(0.0, funded_total - spend_since_checkpoint), 2)

        # 7-day burn rate for runway estimation
        burn_7d = sum(
            _rate_for_category(rates, event.category, event.billable)
            for event in recent_7d
            if event.status in sent_statuses
        )
        daily_burn_rate = round(burn_7d / 7.0, 2)
        estimated_days_remaining = (
            int(available_balance // daily_burn_rate)
            if available_balance is not None and daily_burn_rate > 0
            else None
        )
        unit_for_estimate = cost_per_message or float(rates.get("marketing") or 0.88)
        estimated_messages_remaining = (
            int(available_balance // unit_for_estimate)
            if available_balance is not None and unit_for_estimate > 0
            else None
        )

        payment_blocked = bool(sync_state.get("payment_blocked_131042_at"))
        if payment_blocked:
            alert_level = "critical"
            recharge_message = (
                "Meta rejected a message due to insufficient funds (error 131042). "
                "Recharge your Meta Business Suite balance immediately."
            )
        elif available_balance is None:
            alert_level = "meta_managed"
            recharge_message = (
                "Spend and message volume sync directly from Meta every 6 hours. "
                "Prepaid UPI balance is managed in Meta Business Suite (error 131042 triggers an instant alert)."
            )
        elif available_balance <= 0:
            alert_level = "critical"
            recharge_message = (
                f"Estimated WhatsApp balance is {currency} 0.00. Recharge Meta Business Suite now."
            )
        elif available_balance <= threshold:
            alert_level = "warning"
            recharge_message = (
                f"Available balance ({currency} {available_balance:.2f}) is at or below your "
                f"recharge alert threshold ({currency} {threshold:.2f}). Time to recharge."
            )
        else:
            alert_level = "healthy"
            recharge_message = (
                f"Available balance ({currency} {available_balance:.2f}) is above your "
                f"{currency} {threshold:.2f} recharge threshold."
            )

        business_id = settings.meta_business_id
        billing_account_id = settings.meta_billing_account_id
        meta_billing_url = (
            f"https://business.facebook.com/billing_hub/accounts/details"
            f"?asset_id={billing_account_id}&business_id={business_id}"
            if business_id and billing_account_id
            else "https://business.facebook.com/billing_hub/accounts"
        )

        return {
            "currency": currency,
            "messages": {
                "total_sent": total_sent,
                "delivered": delivered_count,
                "read": read_count,
                "failed": failed_count,
                "billable": billable_count,
                "free_service": free_service_count,
                "meta_reported_volume": meta_synced_volume,
                "by_source": by_source,
                "by_category": list(by_category.values()),
            },
            "costs": {
                "total_cost": round(total_cost, 2),
                "estimated_local_cost": round(local_estimated_cost, 2),
                "meta_synced_cost": round(meta_synced_cost, 2),
                "cost_per_message": cost_per_message,
                "cost_per_billable_message": cost_per_billable,
                "daily_burn_rate": daily_burn_rate,
            },
            "balance": {
                "available": available_balance,
                "funded_since_checkpoint": round(funded_total, 2) if checkpoint_at else None,
                "spend_since_checkpoint": round(spend_since_checkpoint, 2) if checkpoint_at else 0.0,
                "checkpoint_at": checkpoint_at.isoformat() if checkpoint_at else None,
                "source": balance_source,
                "low_balance_threshold": threshold,
                "alert_level": alert_level,
                "recharge_required": alert_level in {"critical", "warning"},
                "recharge_message": recharge_message,
                "estimated_messages_remaining": estimated_messages_remaining,
                "estimated_days_remaining": estimated_days_remaining,
                "meta_billing_url": meta_billing_url,
            },
            "config": config,
            "sync": {
                "mode": sync_state.get("mode", "unconfigured"),
                "last_synced_at": sync_state.get("last_synced_at"),
                "next_sync_at": sync_state.get("next_sync_at"),
                "poll_interval_hours": int(config.get("poll_interval_hours") or 6),
                "last_error": sync_state.get("last_error"),
                "payment_blocked_131042_at": sync_state.get("payment_blocked_131042_at"),
                "payment_blocked_error": sync_state.get("payment_blocked_error"),
            },
            "recharges": recent_recharges,
        }


class BillingSyncScheduler:
    """Polls Meta Graph API every 6 hours to refresh WABA spend and credit-line balance."""

    def __init__(
        self,
        repository: Any,
        waba: WABAClient,
        settings: Settings,
        poll_seconds: int | None = None,
    ) -> None:
        self.repository = repository
        self.waba = waba
        self.settings = settings
        self.default_poll_seconds = max(300, poll_seconds or settings.billing_poll_seconds)
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._sync_lock = asyncio.Lock()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="meta-billing-sync")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def sync_now(self) -> dict[str, Any]:
        """Execute one synchronization against Meta Graph API (extendedcredits + pricing_analytics)."""
        async with self._sync_lock:
            now = datetime.now(UTC)
            config = await self.repository.get_billing_config()
            interval_hours = max(1, min(24, int(config.get("poll_interval_hours") or 6)))
            next_sync = (now + timedelta(hours=interval_hours)).isoformat()

            is_configured = self.waba.configured
            if hasattr(self.waba, "active_connection_info"):
                try:
                    conn_info = await self.waba.active_connection_info()
                    is_configured = bool(conn_info.get("configured") or is_configured)
                except Exception:
                    pass
            if not is_configured:
                await self.repository.save_billing_sync_state(
                    {
                        "mode": "unconfigured",
                        "last_synced_at": now.isoformat(),
                        "next_sync_at": next_sync,
                        "last_error": "WhatsApp Cloud API access token is not configured on this server.",
                    }
                )
                return await self.repository.billing_summary(self.settings)

            checkpoint_at, _, _ = await self.repository.latest_balance_checkpoint()
            reset_at = _parse_iso(config.get("counter_reset_at"))
            window_start = checkpoint_at or reset_at or (now - timedelta(days=30))
            if window_start > now - timedelta(hours=1):
                window_start = now - timedelta(hours=1)
            # Meta pricing_analytics look-back cap safety (max 90 days)
            earliest = now - timedelta(days=90)
            if window_start < earliest:
                window_start = earliest

            patch: dict[str, Any] = {
                "last_synced_at": now.isoformat(),
                "next_sync_at": next_sync,
                "last_error": None,
            }
            errors: list[str] = []

            credit = await self.waba.fetch_extended_credits()
            if credit is not None:
                patch.update(
                    {
                        "mode": "extended_credit",
                        "meta_credit_available": credit["credit_available"],
                        "meta_credit_balance": credit["balance"],
                        "meta_credit_max_balance": credit["max_balance"],
                        "meta_credit_currency": credit["currency"],
                    }
                )
            else:
                patch["mode"] = "prepaid_analytics"

            try:
                analytics = await self.waba.fetch_pricing_analytics(window_start, now)
                patch.update(
                    {
                        "meta_analytics_window_start": analytics["window_start"],
                        "meta_analytics_window_end": analytics["window_end"],
                        "meta_analytics_total_volume": analytics["total_volume"],
                        "meta_analytics_billable_volume": analytics["billable_volume"],
                        "meta_analytics_total_cost": analytics["total_cost"],
                        "meta_analytics_by_category": analytics["by_category"],
                    }
                )
            except WABAError as exc:
                errors.append(str(exc)[:300])
                LOGGER.warning(
                    "meta_billing_sync_failed",
                    extra={"event": "meta_billing_sync_failed", "error": str(exc)[:300]},
                )

            if errors:
                patch["last_error"] = "; ".join(errors)

            # Refresh live Meta portfolio messaging tier during the 6-hour sync as well.
            if hasattr(self.waba, "account_health"):
                try:
                    await self.waba.account_health()
                except WABAError:
                    pass

            await self.repository.save_billing_sync_state(patch)
            return await self.repository.billing_summary(self.settings)

    async def _run(self) -> None:
        while not self._stopping.is_set():
            wait_seconds = self.default_poll_seconds
            try:
                config = await self.repository.get_billing_config()
                interval_seconds = max(300, int(config.get("poll_interval_hours") or 6) * 3600)
                sync_state = await self.repository.get_billing_sync_state()
                last_synced = _parse_iso(sync_state.get("last_synced_at"))
                now = datetime.now(UTC)
                if last_synced is None or (now - last_synced).total_seconds() >= interval_seconds:
                    await self.sync_now()
                    wait_seconds = interval_seconds
                else:
                    remaining = interval_seconds - (now - last_synced).total_seconds()
                    wait_seconds = max(60, int(remaining))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception(
                    "billing_sync_scheduler_failed",
                    extra={"event": "billing_sync_scheduler_failed"},
                )
                wait_seconds = 600
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=wait_seconds)
            except TimeoutError:
                pass
