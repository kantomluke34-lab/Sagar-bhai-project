"""Shared send admission for workers using the same WhatsApp sender."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .database import CampaignRecipientWindow, Database, WhatsAppSendPacing

SENDER_SEND_GAP = timedelta(seconds=1)
RECIPIENT_SEND_GAP = timedelta(seconds=6)
CAMPAIGN_SLOT_LEASE = timedelta(seconds=60)
CAMPAIGN_RECIPIENT_WINDOW = timedelta(hours=24)
MARKETING_CAP_COOLDOWN_DEFAULT = timedelta(hours=24)


class SendPacing:
    def __init__(
        self, database: Database, sender_id: str, *, campaign_recipient_limit: int = 0
    ) -> None:
        self.database = database
        self.sender_id = sender_id
        self.sender_key = f"{sender_id}:sender"
        self.campaign_key = f"{sender_id}:campaign"
        self.campaign_recipient_limit = campaign_recipient_limit

    @staticmethod
    def _normalized_phone(phone: str) -> str:
        normalized = "".join(character for character in phone if character.isdecimal())
        if len(normalized) == 10 and normalized[0] in "6789":
            normalized = f"91{normalized}"
        return normalized

    def _recipient_key(self, phone: str) -> str:
        return f"{self.sender_key}:recipient:{self._normalized_phone(phone)}"

    def _marketing_cap_key(self, phone: str) -> str:
        return f"{self.sender_key}:marketing_cap:{self._normalized_phone(phone)}"

    @staticmethod
    async def _locked_slot(
        session: AsyncSession, key: str, now: datetime
    ) -> WhatsAppSendPacing:
        # All mutations acquire the sender row first, even when the rows do not exist yet.
        await session.execute(
            insert(WhatsAppSendPacing).values(key=key, available_at=now).on_conflict_do_nothing()
        )
        return (await session.scalars(
            select(WhatsAppSendPacing).where(WhatsAppSendPacing.key == key).with_for_update()
        )).one()

    async def reserve(
        self,
        phone: str,
        campaign_delay: float | None,
        *,
        business_initiated: bool = False,
        is_marketing: bool = False,
        sender_gap_seconds: float | None = None,
        pair_gap_seconds: float | None = None,
        recipient_limit_override: int | None = None,
    ) -> tuple[float, str | None, bool]:
        """Return (wait_seconds, campaign_lease, budget_or_cap_blocked).

        Enforces:
        - Meta per-phone throughput gap (`sender_gap_seconds`, default 1s / burst rate)
        - Meta 6-second pair rate limit (`pair_gap_seconds`, min 6s, error 131056)
        - Meta per-user marketing frequency cap cooldown (error 131049/131066)
        - Rolling 24h unique business-initiated recipient cap (portfolio messaging tier)
        """
        effective_sender_gap = (
            timedelta(seconds=max(0.05, float(sender_gap_seconds)))
            if sender_gap_seconds is not None
            else SENDER_SEND_GAP
        )
        effective_pair_gap = (
            timedelta(seconds=max(6.0, float(pair_gap_seconds)))
            if pair_gap_seconds is not None
            else RECIPIENT_SEND_GAP
        )
        cap_limit = (
            recipient_limit_override
            if recipient_limit_override is not None
            else self.campaign_recipient_limit
        )
        async with self.database.session_factory() as session, session.begin():
            snapshot = await session.scalar(select(func.clock_timestamp()))
            sender = await self._locked_slot(session, self.sender_key, snapshot)
            now = await session.scalar(select(func.clock_timestamp()))
            recipient = await self._locked_slot(session, self._recipient_key(phone), now)
            campaign = (
                await self._locked_slot(session, self.campaign_key, now)
                if campaign_delay is not None
                else None
            )
            if is_marketing:
                cap_row = await session.get(WhatsAppSendPacing, self._marketing_cap_key(phone))
                if cap_row and cap_row.available_at > now:
                    return (cap_row.available_at - now).total_seconds(), None, True

            ready_at = max(sender.available_at, recipient.available_at)
            if campaign:
                ready_at = max(ready_at, campaign.available_at)
            if (campaign or business_initiated) and cap_limit > 0:
                budget_wait = await self._recipient_budget_wait(session, phone, now, cap_limit)
                if budget_wait:
                    return max(budget_wait, (ready_at - now).total_seconds()), None, True
            if ready_at > now:
                return (ready_at - now).total_seconds(), None, False

            sender.available_at = now + effective_sender_gap
            recipient.available_at = now + effective_pair_gap
            if campaign:
                token = str(uuid4())
                campaign.available_at = now + CAMPAIGN_SLOT_LEASE
                campaign.lease_token = token
                return 0, token, False
            if business_initiated and cap_limit > 0:
                await self._touch_recipient_window(session, phone, now)
            return 0, None, False

    async def _touch_recipient_window(
        self, session: AsyncSession, phone: str, now: datetime
    ) -> None:
        entry = insert(CampaignRecipientWindow).values(
            sender_id=self.sender_id,
            phone=self._normalized_phone(phone),
            expires_at=now + CAMPAIGN_RECIPIENT_WINDOW,
        )
        await session.execute(
            entry.on_conflict_do_update(
                index_elements=[CampaignRecipientWindow.sender_id, CampaignRecipientWindow.phone],
                set_={"expires_at": entry.excluded.expires_at},
            )
        )

    async def _recipient_budget_wait(
        self, session: AsyncSession, phone: str, now: datetime, limit: int
    ) -> float:
        if not limit:
            return 0
        window = await session.get(
            CampaignRecipientWindow, (self.sender_id, self._normalized_phone(phone))
        )
        if window and window.expires_at > now:
            return 0
        active = (
            select(CampaignRecipientWindow.expires_at)
            .where(
                CampaignRecipientWindow.sender_id == self.sender_id,
                CampaignRecipientWindow.expires_at > now,
            )
            .order_by(CampaignRecipientWindow.expires_at.desc())
            .limit(1)
            .offset(limit - 1)
        )
        # If the operator lowered the cap, more than one existing entry may need to expire.
        next_opening = await session.scalar(active)
        return (next_opening - now).total_seconds() if next_opening else 0

    async def begin_campaign_attempt(self, token: str, phone: str) -> bool:
        """Count the recipient immediately before submitting, with a live campaign lease."""
        async with self.database.session_factory() as session, session.begin():
            now = await session.scalar(select(func.clock_timestamp()))
            await self._locked_slot(session, self.sender_key, now)
            campaign = await self._locked_slot(session, self.campaign_key, now)
            now = await session.scalar(select(func.clock_timestamp()))
            if campaign.lease_token != token or campaign.available_at <= now:
                return False
            campaign.available_at = now + CAMPAIGN_SLOT_LEASE
            await self._touch_recipient_window(session, phone, now)
            expired = (
                select(CampaignRecipientWindow.phone)
                .where(
                    CampaignRecipientWindow.sender_id == self.sender_id,
                    CampaignRecipientWindow.expires_at <= now,
                )
                .limit(1000)
            )
            await session.execute(
                delete(CampaignRecipientWindow).where(
                    CampaignRecipientWindow.sender_id == self.sender_id,
                    CampaignRecipientWindow.phone.in_(expired),
                )
            )
            return True

    async def prune_expired_recipients(self) -> None:
        async with self.database.session_factory() as session, session.begin():
            now = await session.scalar(select(func.clock_timestamp()))
            await self._locked_slot(session, self.sender_key, now)
            # Expired rows add no safety. Keep a small age buffer and bound cleanup work.
            for prefix in (f"{self.sender_key}:recipient:", f"{self.sender_key}:marketing_cap:"):
                stale = (
                    select(WhatsAppSendPacing.key)
                    .where(
                        WhatsAppSendPacing.key.startswith(prefix, autoescape=True),
                        WhatsAppSendPacing.available_at < now - timedelta(hours=24),
                    )
                    .order_by(WhatsAppSendPacing.available_at)
                    .limit(1000)
                )
                await session.execute(delete(WhatsAppSendPacing).where(WhatsAppSendPacing.key.in_(stale)))

    async def finish_campaign(self, token: str, delay: float) -> None:
        async with self.database.session_factory() as session, session.begin():
            now = await session.scalar(select(func.clock_timestamp()))
            await self._locked_slot(session, self.sender_key, now)
            campaign = await self._locked_slot(session, self.campaign_key, now)
            if campaign.lease_token == token:
                now = await session.scalar(select(func.clock_timestamp()))
                campaign.available_at = now + timedelta(seconds=delay)
                campaign.lease_token = None

    async def defer_recipient(
        self, phone: str, retry_after: int, *, occurred_at: datetime | None = None
    ) -> None:
        async with self.database.session_factory() as session, session.begin():
            now = await session.scalar(select(func.clock_timestamp()))
            await self._locked_slot(session, self.sender_key, now)
            until = (occurred_at or now) + max(RECIPIENT_SEND_GAP, timedelta(seconds=retry_after))
            if until <= now:
                return
            recipient = await self._locked_slot(session, self._recipient_key(phone), now)
            recipient.available_at = max(recipient.available_at, until)

    async def defer_recipient_marketing(
        self,
        phone: str,
        cooldown_hours: int = 24,
        *,
        occurred_at: datetime | None = None,
    ) -> None:
        """Suppress marketing templates to a user after Meta 131049/131066 frequency cap."""
        hours = max(24, min(72, int(cooldown_hours or 24)))
        async with self.database.session_factory() as session, session.begin():
            now = await session.scalar(select(func.clock_timestamp()))
            await self._locked_slot(session, self.sender_key, now)
            until = (occurred_at or now) + timedelta(hours=hours)
            if until <= now:
                return
            slot = await self._locked_slot(session, self._marketing_cap_key(phone), now)
            slot.available_at = max(slot.available_at, until)

    async def status_snapshot(self) -> dict[str, Any]:
        """Return live rolling 24h recipient usage and active pair/marketing suppressions."""
        async with self.database.session_factory() as session:
            now = await session.scalar(select(func.clock_timestamp()))
            active_24h = int(
                await session.scalar(
                    select(func.count(CampaignRecipientWindow.phone)).where(
                        CampaignRecipientWindow.sender_id == self.sender_id,
                        CampaignRecipientWindow.expires_at > now,
                    )
                )
                or 0
            )
            active_pair_deferrals = int(
                await session.scalar(
                    select(func.count(WhatsAppSendPacing.key)).where(
                        WhatsAppSendPacing.key.startswith(
                            f"{self.sender_key}:recipient:", autoescape=True
                        ),
                        WhatsAppSendPacing.available_at > now,
                    )
                )
                or 0
            )
            active_marketing_caps = int(
                await session.scalar(
                    select(func.count(WhatsAppSendPacing.key)).where(
                        WhatsAppSendPacing.key.startswith(
                            f"{self.sender_key}:marketing_cap:", autoescape=True
                        ),
                        WhatsAppSendPacing.available_at > now,
                    )
                )
                or 0
            )
            return {
                "active_24h_recipients": active_24h,
                "active_pair_deferrals": active_pair_deferrals,
                "active_marketing_caps": active_marketing_caps,
            }
