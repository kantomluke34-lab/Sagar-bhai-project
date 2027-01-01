"""Persistence for CRM deals pipeline, follow-up tasks, global search, and Contact 360 context."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .database import Contact, Conversation, CRMTask, Database, Deal, Meeting, as_dict

DEAL_STAGES: tuple[str, ...] = (
    "new",
    "qualified",
    "demo_scheduled",
    "proposal",
    "won",
    "lost",
)
OPEN_DEAL_STAGES: frozenset[str] = frozenset({"new", "qualified", "demo_scheduled", "proposal"})
DEAL_STAGE_DEFAULT_PROB: dict[str, int] = {
    "new": 15,
    "qualified": 35,
    "demo_scheduled": 55,
    "proposal": 75,
    "won": 100,
    "lost": 0,
}
STALE_DEAL_DAYS = 7

_DEAL_TO_CONTACT_STAGE: dict[str, str] = {
    "new": "new",
    "qualified": "qualified",
    "demo_scheduled": "qualified",
    "proposal": "proposal",
    "won": "won",
    "lost": "lost",
}
_CONTACT_STAGE_RANK: dict[str, int] = {
    "new": 0,
    "qualified": 1,
    "proposal": 2,
    "won": 3,
}

_DEAL_WRITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "contact_id",
        "title",
        "company",
        "product_line",
        "seat_count",
        "value_inr",
        "stage",
        "probability",
        "owner_name",
        "expected_close_date",
        "lost_reason",
        "notes",
    }
)
_TASK_WRITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "contact_id",
        "deal_id",
        "title",
        "task_type",
        "due_at",
        "priority",
        "status",
        "assigned_to",
    }
)


def _escape_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _enrich_deal(deal: Deal, contact: Contact | None, now: datetime) -> dict[str, Any]:
    item = as_dict(deal)
    item["contact_name"] = contact.name if contact else None
    item["contact_phone"] = contact.phone if contact else None
    entered = _ensure_utc(deal.stage_entered_at or deal.created_at) or now
    days_in_stage = max(0, int((now - entered).total_seconds() // 86400))
    item["days_in_stage"] = days_in_stage
    item["is_stale"] = deal.stage in OPEN_DEAL_STAGES and days_in_stage >= STALE_DEAL_DAYS
    return item


def _enrich_task(
    task: CRMTask, contact: Contact | None, deal: Deal | None, now: datetime
) -> dict[str, Any]:
    item = as_dict(task)
    item["contact_name"] = contact.name if contact else None
    item["contact_phone"] = contact.phone if contact else None
    item["deal_title"] = deal.title if deal else None
    due = _ensure_utc(task.due_at)
    item["is_overdue"] = bool(task.status == "open" and due is not None and due < now)
    return item


async def _sync_contact_stage_for_deal(
    session: AsyncSession, contact: Contact, deal_stage: str, *, deal_id: int | None = None
) -> None:
    mapped = _DEAL_TO_CONTACT_STAGE.get(deal_stage)
    if not mapped:
        return
    if mapped == "won":
        contact.lead_stage = "won"
        return
    if mapped == "lost":
        if contact.lead_stage == "won":
            return
        other_active_query = select(Deal.id).where(
            Deal.contact_id == contact.id,
            Deal.stage.in_(tuple(OPEN_DEAL_STAGES | {"won"})),
        )
        if deal_id is not None:
            other_active_query = other_active_query.where(Deal.id != deal_id)
        if await session.scalar(other_active_query.limit(1)) is None:
            contact.lead_stage = "lost"
        return
    current_rank = _CONTACT_STAGE_RANK.get(contact.lead_stage, -1)
    next_rank = _CONTACT_STAGE_RANK.get(mapped, 0)
    if next_rank > current_rank:
        contact.lead_stage = mapped


class CRMDealsRepository:
    """Mixin for CRM deals pipeline, follow-up tasks, global search, and Contact 360 context."""

    database: Database

    async def list_deals(
        self,
        q: str = "",
        stage: str = "",
        owner: str = "",
        product_line: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        statement = (
            select(Deal, Contact)
            .outerjoin(Contact, Contact.id == Deal.contact_id)
            .order_by(Deal.updated_at.desc(), Deal.id.desc())
            .limit(500)
        )
        clean_q = str(q or "").strip()
        if clean_q:
            pattern = f"%{_escape_like(clean_q)}%"
            statement = statement.where(
                or_(
                    Deal.title.ilike(pattern, escape="\\"),
                    Deal.company.ilike(pattern, escape="\\"),
                    Deal.product_line.ilike(pattern, escape="\\"),
                    Deal.owner_name.ilike(pattern, escape="\\"),
                    Contact.name.ilike(pattern, escape="\\"),
                    Contact.phone.ilike(pattern, escape="\\"),
                )
            )
        clean_stage = str(stage or "").strip()
        if clean_stage:
            statement = statement.where(Deal.stage == clean_stage)
        clean_owner = str(owner or "").strip()
        if clean_owner:
            statement = statement.where(func.lower(Deal.owner_name) == clean_owner.lower())
        clean_product = str(product_line or "").strip()
        if clean_product:
            statement = statement.where(func.lower(Deal.product_line) == clean_product.lower())

        async with self.database.session_factory() as session:
            rows = (await session.execute(statement)).all()

        items = [_enrich_deal(deal, contact, now) for deal, contact in rows]
        by_stage: dict[str, dict[str, Any]] = {
            st: {"count": 0, "value_inr": 0.0} for st in DEAL_STAGES
        }
        total_value_inr = 0.0
        weighted_value_inr = 0.0
        won_value_inr = 0.0
        open_count = 0

        for item in items:
            val = float(item.get("value_inr") or 0.0)
            prob = int(item.get("probability") or 0)
            st = str(item.get("stage") or "new")
            bucket = by_stage.setdefault(st, {"count": 0, "value_inr": 0.0})
            bucket["count"] += 1
            bucket["value_inr"] = round(bucket["value_inr"] + val, 2)
            if st in OPEN_DEAL_STAGES:
                open_count += 1
                total_value_inr += val
                weighted_value_inr += val * (prob / 100.0)
            elif st == "won":
                won_value_inr += val

        return {
            "items": items,
            "summary": {
                "total_value_inr": round(total_value_inr, 2),
                "weighted_value_inr": round(weighted_value_inr, 2),
                "won_value_inr": round(won_value_inr, 2),
                "open_count": open_count,
                "by_stage": by_stage,
            },
        }

    async def create_deal(self, values: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(UTC)
        payload = {k: v for k, v in values.items() if k in _DEAL_WRITABLE_FIELDS}
        stage = str(payload.get("stage") or "new")
        payload["stage"] = stage
        if payload.get("probability") is None:
            payload["probability"] = DEAL_STAGE_DEFAULT_PROB.get(stage, 20)
        if isinstance(payload.get("company"), str):
            payload["company"] = payload["company"].strip() or None
        if isinstance(payload.get("owner_name"), str):
            payload["owner_name"] = payload["owner_name"].strip() or None
        if isinstance(payload.get("lost_reason"), str):
            payload["lost_reason"] = payload["lost_reason"].strip() or None

        async with self.database.session_factory() as session:
            contact: Contact | None = None
            contact_id = payload.get("contact_id")
            if contact_id is not None:
                contact = await session.get(Contact, int(contact_id))
                if contact is None:
                    raise ValueError("Contact not found")
                if not payload.get("company") and contact.company:
                    payload["company"] = contact.company

            deal = Deal(**payload, stage_entered_at=now)
            session.add(deal)
            await session.flush()
            if contact is not None:
                await _sync_contact_stage_for_deal(session, contact, deal.stage, deal_id=deal.id)
            await session.commit()
            await session.refresh(deal)
            return _enrich_deal(deal, contact, now)

    async def update_deal(self, deal_id: int, values: dict[str, Any]) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        updates = {k: v for k, v in values.items() if k in _DEAL_WRITABLE_FIELDS}

        async with self.database.session_factory() as session:
            deal = await session.get(Deal, deal_id, with_for_update=True)
            if deal is None:
                return None

            if "contact_id" in updates and updates["contact_id"] is not None:
                target_contact = await session.get(Contact, int(updates["contact_id"]))
                if target_contact is None:
                    raise ValueError("Contact not found")

            stage_changed = False
            new_stage = updates.get("stage")
            if new_stage is not None and new_stage != deal.stage:
                stage_changed = True
                deal.stage_entered_at = now
                if "probability" not in updates or updates["probability"] is None:
                    updates["probability"] = DEAL_STAGE_DEFAULT_PROB.get(
                        str(new_stage), deal.probability
                    )
                if new_stage != "lost" and "lost_reason" not in updates:
                    deal.lost_reason = None

            for key, value in updates.items():
                if key in {"company", "owner_name", "lost_reason"} and isinstance(value, str):
                    value = value.strip() or None
                if key == "probability" and value is None:
                    continue
                setattr(deal, key, value)

            contact: Contact | None = None
            if deal.contact_id is not None:
                contact = await session.get(Contact, deal.contact_id)
                if contact is not None:
                    if not deal.company and contact.company:
                        deal.company = contact.company
                    if stage_changed:
                        await _sync_contact_stage_for_deal(
                            session, contact, deal.stage, deal_id=deal.id
                        )

            await session.commit()
            await session.refresh(deal)
            return _enrich_deal(deal, contact, now)

    async def delete_deal(self, deal_id: int) -> bool:
        async with self.database.session_factory() as session:
            deal = await session.get(Deal, deal_id)
            if deal is None:
                return False
            await session.delete(deal)
            await session.commit()
            return True

    async def list_tasks(
        self,
        status: str = "",
        contact_id: int | None = None,
        deal_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        now = datetime.now(UTC)
        safe_limit = max(1, min(int(limit or 100), 500))
        statement = (
            select(CRMTask, Contact, Deal)
            .outerjoin(Contact, Contact.id == CRMTask.contact_id)
            .outerjoin(Deal, Deal.id == CRMTask.deal_id)
        )
        clean_status = str(status or "").strip()
        if clean_status:
            statement = statement.where(CRMTask.status == clean_status)
        if contact_id is not None:
            statement = statement.where(CRMTask.contact_id == contact_id)
        if deal_id is not None:
            statement = statement.where(CRMTask.deal_id == deal_id)

        statement = statement.order_by(
            case((CRMTask.status == "open", 0), else_=1),
            CRMTask.due_at.asc().nullslast(),
            CRMTask.id.desc(),
        ).limit(safe_limit)

        async with self.database.session_factory() as session:
            rows = (await session.execute(statement)).all()

        return [_enrich_task(task, contact, deal, now) for task, contact, deal in rows]

    async def create_task(self, values: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(UTC)
        payload = {k: v for k, v in values.items() if k in _TASK_WRITABLE_FIELDS}
        if isinstance(payload.get("assigned_to"), str):
            payload["assigned_to"] = payload["assigned_to"].strip() or None

        async with self.database.session_factory() as session:
            deal: Deal | None = None
            contact: Contact | None = None
            if payload.get("deal_id") is not None:
                deal = await session.get(Deal, int(payload["deal_id"]))
                if deal is None:
                    raise ValueError("Deal not found")
                if payload.get("contact_id") is None and deal.contact_id is not None:
                    payload["contact_id"] = deal.contact_id
            if payload.get("contact_id") is not None:
                contact = await session.get(Contact, int(payload["contact_id"]))
                if contact is None:
                    raise ValueError("Contact not found")

            completed_at = now if payload.get("status") == "done" else None
            task = CRMTask(**payload, completed_at=completed_at)
            session.add(task)
            await session.commit()
            await session.refresh(task)
            return _enrich_task(task, contact, deal, now)

    async def update_task(self, task_id: int, values: dict[str, Any]) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        updates = {k: v for k, v in values.items() if k in _TASK_WRITABLE_FIELDS}

        async with self.database.session_factory() as session:
            task = await session.get(CRMTask, task_id, with_for_update=True)
            if task is None:
                return None

            if "contact_id" in updates and updates["contact_id"] is not None:
                if await session.get(Contact, int(updates["contact_id"])) is None:
                    raise ValueError("Contact not found")
            if "deal_id" in updates and updates["deal_id"] is not None:
                if await session.get(Deal, int(updates["deal_id"])) is None:
                    raise ValueError("Deal not found")

            for key, value in updates.items():
                if key == "assigned_to" and isinstance(value, str):
                    value = value.strip() or None
                setattr(task, key, value)

            if "status" in updates:
                if updates["status"] == "done":
                    task.completed_at = now
                elif updates["status"] == "open":
                    task.completed_at = None

            await session.commit()
            await session.refresh(task)
            contact = await session.get(Contact, task.contact_id) if task.contact_id else None
            deal = await session.get(Deal, task.deal_id) if task.deal_id else None
            return _enrich_task(task, contact, deal, now)

    async def delete_task(self, task_id: int) -> bool:
        async with self.database.session_factory() as session:
            task = await session.get(CRMTask, task_id)
            if task is None:
                return False
            await session.delete(task)
            await session.commit()
            return True

    async def global_search(self, q: str, limit: int = 6) -> dict[str, list[dict[str, Any]]]:
        clean_q = str(q or "").strip()
        if not clean_q:
            return {"contacts": [], "deals": [], "meetings": []}
        safe_limit = max(1, min(int(limit or 6), 25))
        pattern = f"%{_escape_like(clean_q)}%"

        async with self.database.session_factory() as session:
            contact_rows = (
                await session.execute(
                    select(
                        Contact.id,
                        Contact.name,
                        Contact.phone,
                        Contact.company,
                        Contact.email,
                        Contact.city,
                        Contact.lead_stage,
                    )
                    .where(
                        or_(
                            Contact.name.ilike(pattern, escape="\\"),
                            Contact.phone.ilike(pattern, escape="\\"),
                            Contact.company.ilike(pattern, escape="\\"),
                            Contact.email.ilike(pattern, escape="\\"),
                            Contact.city.ilike(pattern, escape="\\"),
                        )
                    )
                    .order_by(Contact.updated_at.desc(), Contact.id.desc())
                    .limit(safe_limit)
                )
            ).all()

            deal_rows = (
                await session.execute(
                    select(
                        Deal.id,
                        Deal.title,
                        Deal.company,
                        Deal.product_line,
                        Deal.value_inr,
                        Deal.stage,
                        Deal.contact_id,
                        Deal.owner_name,
                    )
                    .where(
                        or_(
                            Deal.title.ilike(pattern, escape="\\"),
                            Deal.company.ilike(pattern, escape="\\"),
                            Deal.product_line.ilike(pattern, escape="\\"),
                            Deal.owner_name.ilike(pattern, escape="\\"),
                        )
                    )
                    .order_by(Deal.updated_at.desc(), Deal.id.desc())
                    .limit(safe_limit)
                )
            ).all()

            meeting_rows = (
                await session.execute(
                    select(
                        Meeting.id,
                        Meeting.name,
                        Meeting.phone,
                        Meeting.company,
                        Meeting.interest,
                        Meeting.status,
                        Meeting.start_at,
                        Meeting.contact_id,
                    )
                    .where(
                        or_(
                            Meeting.name.ilike(pattern, escape="\\"),
                            Meeting.phone.ilike(pattern, escape="\\"),
                            Meeting.company.ilike(pattern, escape="\\"),
                            Meeting.interest.ilike(pattern, escape="\\"),
                            Meeting.purpose.ilike(pattern, escape="\\"),
                        )
                    )
                    .order_by(Meeting.start_at.desc(), Meeting.id.desc())
                    .limit(safe_limit)
                )
            ).all()

        return {
            "contacts": [dict(row._mapping) for row in contact_rows],
            "deals": [dict(row._mapping) for row in deal_rows],
            "meetings": [dict(row._mapping) for row in meeting_rows],
        }

    async def pipeline_analytics(self) -> dict[str, Any]:
        now = datetime.now(UTC)
        async with self.database.session_factory() as session:
            stage_rows = (
                await session.execute(
                    select(
                        Deal.stage,
                        func.count(Deal.id),
                        func.coalesce(func.sum(Deal.value_inr), 0.0),
                        func.coalesce(
                            func.sum(Deal.value_inr * Deal.probability / 100.0), 0.0
                        ),
                    ).group_by(Deal.stage)
                )
            ).all()

            open_tasks_count = int(
                await session.scalar(
                    select(func.count(CRMTask.id)).where(CRMTask.status == "open")
                )
                or 0
            )
            overdue_tasks_count = int(
                await session.scalar(
                    select(func.count(CRMTask.id)).where(
                        CRMTask.status == "open",
                        CRMTask.due_at.is_not(None),
                        CRMTask.due_at < now,
                    )
                )
                or 0
            )

            upcoming_rows = (
                await session.execute(
                    select(CRMTask, Contact, Deal)
                    .outerjoin(Contact, Contact.id == CRMTask.contact_id)
                    .outerjoin(Deal, Deal.id == CRMTask.deal_id)
                    .where(CRMTask.status == "open")
                    .order_by(CRMTask.due_at.asc().nullslast(), CRMTask.id.desc())
                    .limit(8)
                )
            ).all()

        stage_map: dict[str, tuple[int, float, float]] = {
            str(st): (int(cnt or 0), float(val or 0.0), float(weighted or 0.0))
            for st, cnt, val, weighted in stage_rows
        }

        open_deals_count = 0
        open_value_inr = 0.0
        weighted_forecast_inr = 0.0
        won_value_inr = 0.0
        by_stage: list[dict[str, Any]] = []

        ordered_stages = list(DEAL_STAGES) + [
            st for st in stage_map if st not in DEAL_STAGES
        ]
        for st in ordered_stages:
            cnt, val, weighted = stage_map.get(st, (0, 0.0, 0.0))
            by_stage.append(
                {
                    "stage": st,
                    "count": cnt,
                    "value_inr": round(val, 2),
                    "weighted_value_inr": round(weighted, 2),
                }
            )
            if st in OPEN_DEAL_STAGES:
                open_deals_count += cnt
                open_value_inr += val
                weighted_forecast_inr += weighted
            elif st == "won":
                won_value_inr += val

        return {
            "open_deals_count": open_deals_count,
            "open_value_inr": round(open_value_inr, 2),
            "weighted_forecast_inr": round(weighted_forecast_inr, 2),
            "won_value_inr": round(won_value_inr, 2),
            "open_tasks_count": open_tasks_count,
            "overdue_tasks_count": overdue_tasks_count,
            "by_stage": by_stage,
            "upcoming_tasks": [
                _enrich_task(task, contact, deal, now) for task, contact, deal in upcoming_rows
            ],
        }

    async def _load_contact_context_in_session(
        self, session: AsyncSession, contact_id: int, contact: Contact | None = None
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        if contact is None:
            contact = await session.get(Contact, contact_id)
        deal_rows = (
            await session.scalars(
                select(Deal)
                .where(Deal.contact_id == contact_id)
                .order_by(Deal.updated_at.desc(), Deal.id.desc())
                .limit(50)
            )
        ).all()
        task_rows = (
            await session.execute(
                select(CRMTask, Deal)
                .outerjoin(Deal, Deal.id == CRMTask.deal_id)
                .where(CRMTask.contact_id == contact_id)
                .order_by(
                    case((CRMTask.status == "open", 0), else_=1),
                    CRMTask.due_at.asc().nullslast(),
                    CRMTask.id.desc(),
                )
                .limit(50)
            )
        ).all()
        meeting_rows = (
            await session.scalars(
                select(Meeting)
                .where(Meeting.contact_id == contact_id)
                .order_by(Meeting.start_at.desc())
                .limit(50)
            )
        ).all()
        conversation_id = await session.scalar(
            select(Conversation.id).where(Conversation.contact_id == contact_id).limit(1)
        )
        return {
            "deals": [_enrich_deal(deal, contact, now) for deal in deal_rows],
            "tasks": [_enrich_task(task, contact, deal, now) for task, deal in task_rows],
            "meetings": [as_dict(row) for row in meeting_rows],
            "conversation_id": int(conversation_id) if conversation_id is not None else None,
        }

    async def contact_context_bundle(self, contact_id: int) -> dict[str, Any]:
        async with self.database.session_factory() as session:
            return await self._load_contact_context_in_session(session, contact_id)
