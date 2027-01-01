"""Read models for the WhatsApp inbox."""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select, tuple_
from sqlalchemy.orm import aliased

from .database import BotReplyJob, Contact, Conversation, Database, Message, as_dict


class InboxQueries:
    database: Database

    async def list_conversations(
        self, query: str = "", *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        preview = aliased(Message)
        latest_body = (
            select(preview.body)
            .where(preview.conversation_id == Conversation.id)
            .order_by(preview.occurred_at.desc(), preview.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        statement = (
            select(Conversation, Contact.name, latest_body)
            .join(Contact, Contact.id == Conversation.contact_id)
            .order_by(Conversation.last_message_at.desc().nullslast(), Conversation.id.desc())
            .limit(limit)
            .offset(offset)
        )
        if query:
            pattern = f"%{query}%"
            statement = statement.where(
                or_(
                    Contact.name.ilike(pattern),
                    Contact.phone.ilike(pattern),
                    Contact.company.ilike(pattern),
                    select(Message.id)
                    .where(Message.conversation_id == Conversation.id, Message.body.ilike(pattern))
                    .exists(),
                )
            )
        async with self.database.session_factory() as session:
            return [
                {**as_dict(conversation), "contact_name": name, "last_message": body or ""}
                for conversation, name, body in (await session.execute(statement)).all()
            ]

    async def list_messages(
        self, conversation_id: int, limit: int = 200, offset: int = 0, *, before_id: int | None = None
    ) -> list[dict[str, Any]]:
        statement = (
            select(Message, BotReplyJob.status)
            .outerjoin(BotReplyJob, BotReplyJob.message_id == Message.id)
            .where(Message.conversation_id == conversation_id)
        )
        if before_id is not None:
            anchor = aliased(Message)
            cursor = (
                select(anchor.occurred_at, anchor.id)
                .where(anchor.id == before_id, anchor.conversation_id == conversation_id)
                .scalar_subquery()
            )
            statement = statement.where(tuple_(Message.occurred_at, Message.id) < cursor)
        async with self.database.session_factory() as session:
            rows = await session.execute(
                statement.order_by(Message.occurred_at.desc(), Message.id.desc())
                .offset(offset)
                .limit(limit)
            )
            return [
                {**as_dict(row), "bot_reply_status": job_status} if job_status else as_dict(row)
                for row, job_status in reversed(rows.all())
            ]
