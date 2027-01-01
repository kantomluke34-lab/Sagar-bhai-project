"""Durable, per-conversation work for incoming WhatsApp messages."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import aliased

from .database import BotReplyJob, Database, Message, as_dict

BOT_REPLY_LEASE = timedelta(minutes=5)


class BotReplyRepository:
    database: Database

    async def claim_bot_reply(self) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        earlier = aliased(BotReplyJob)
        async with self.database.session_factory() as session, session.begin():
            # Never replay a job that could have called Meta or handed off to a DM flow.
            expired = (
                select(BotReplyJob.message_id)
                .where(BotReplyJob.status == "running", BotReplyJob.claim_until <= now)
                .order_by(BotReplyJob.message_id)
                .limit(50)
                .with_for_update(skip_locked=True)
            )
            await session.execute(
                update(BotReplyJob)
                .where(BotReplyJob.message_id.in_(expired))
                .values(
                    status="review",
                    error="Reply worker interrupted. Check the conversation and WhatsApp before resending.",
                    claim_until=None,
                )
            )
            has_earlier_work = (
                select(earlier.message_id)
                .where(
                    earlier.conversation_id == BotReplyJob.conversation_id,
                    earlier.status.in_(("pending", "running")),
                    earlier.message_id < BotReplyJob.message_id,
                )
                .exists()
            )
            job = await session.scalar(
                select(BotReplyJob)
                .where(BotReplyJob.status == "pending", ~has_earlier_work)
                .order_by(BotReplyJob.message_id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                return None
            job.status = "running"
            job.claim_until = now + BOT_REPLY_LEASE
            return as_dict(await session.get(Message, job.message_id))

    async def finish_bot_reply(self, message_id: int, status: str, error: str | None = None) -> None:
        async with self.database.session_factory() as session, session.begin():
            await session.execute(
                update(BotReplyJob)
                .where(BotReplyJob.message_id == message_id, BotReplyJob.status == "running")
                .values(status=status, error=error, claim_until=None)
            )
