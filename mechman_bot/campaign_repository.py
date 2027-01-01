"""Persistence for campaign schedules, recipients, worker leases and run history."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from .database import (
    AppSetting,
    Campaign,
    CampaignDelivery,
    CampaignEvent,
    CampaignRecipient,
    CampaignRun,
    Contact,
    ContactConsent,
    DMFlow,
    DMFlowExecution,
    DMFlowVersion,
    EarlyMessageReceipt,
    MediaAsset,
    MessageTemplate,
    RecipientListMember,
    as_dict,
)
from .delivery_state import (
    RETRY_BACKOFF_MINUTES,
    THROTTLE_SETTING,
    campaign_outcome,
    cooldown_until,
    lock_message_receipt,
    phone_aliases,
    rate_limited_delivery,
    retryable_delivery,
)
from .waba import CAMPAIGN_RETRY_SEND_DELAY

CAMPAIGN_BATCH_SIZE = 50
CAMPAIGN_LEASE = timedelta(minutes=3)


class CampaignRepository:
    """Campaign operations composed into the CRM repository."""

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

    async def get_campaign(
        self, campaign_id: int, *, summary: bool = False, run_id: int | None = None,
        delivery_limit: int | None = None, delivery_offset: int = 0,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            if not campaign:
                return None
            result = as_dict(campaign)
            if summary:
                return {
                    key: result[key]
                    for key in (
                        "id", "status", "sent_count", "delivered_count", "read_count",
                        "failed_count", "uncertain_count", "total_recipients", "updated_at",
                    )
                }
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
            if delivery_limit is None:
                recipients = await session.scalars(
                    select(CampaignRecipient)
                    .where(CampaignRecipient.campaign_id == campaign_id)
                    .order_by(CampaignRecipient.id)
                )
                result["recipients"] = [as_dict(row) for row in recipients]
            runs = (
                await session.scalars(
                    select(CampaignRun)
                    .where(CampaignRun.campaign_id == campaign_id)
                    .order_by(CampaignRun.run_number.desc())
                )
            ).all()
            result["runs"] = [
                {key: value for key, value in as_dict(row).items() if key not in {"worker_token", "lease_until"}}
                for row in runs
            ]
            selected_run = next((run for run in runs if run.id == run_id), None) if run_id else (
                runs[0] if runs else None
            )
            if run_id and not selected_run:
                return None
            result["delivery_run_id"] = selected_run.id if selected_run else None
            result["delivery_run_number"] = selected_run.run_number if selected_run else None
            statement = (
                select(CampaignDelivery, CampaignRecipient.phone, CampaignRecipient.name)
                .join(CampaignRecipient, CampaignRecipient.id == CampaignDelivery.recipient_id)
                .where(CampaignDelivery.run_id == result["delivery_run_id"])
                .order_by(CampaignDelivery.id)
            )
            result["has_more_deliveries"] = False
            if selected_run:
                if delivery_limit is not None:
                    statement = statement.limit(delivery_limit + 1).offset(delivery_offset)
                deliveries = (await session.execute(statement)).all()
                if delivery_limit is not None:
                    result["has_more_deliveries"] = len(deliveries) > delivery_limit
                    deliveries = deliveries[:delivery_limit]
                result["deliveries"] = [
                    {**as_dict(delivery), "phone": phone, "name": name}
                    for delivery, phone, name in deliveries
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
            run = await session.scalar(
                select(CampaignRun)
                .where(CampaignRun.campaign_id == row.id, CampaignRun.status.in_(("running", "paused")))
                .order_by(CampaignRun.run_number.desc())
                .limit(1)
            )
            if run:
                if action == "resume" and run.worker_token:
                    target = "running"
                run.status = "running" if target in {"scheduled", "running"} else target
                if action == "cancel" and not run.worker_token:
                    run.finished_at = datetime.now(UTC)
                    await self._skip_pending_campaign_deliveries(session, run.id)
            row.status = target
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
            failed = [(recipient, delivery) for recipient, delivery in rows if retryable_delivery(delivery)]
            if not failed:
                raise ValueError("There are no eligible failed deliveries to retry")
            now = datetime.now(UTC)
            cooldown = cooldown_until(await session.get(AppSetting, THROTTLE_SETTING))
            latest_failure = max(delivery.updated_at for _, delivery in failed)
            scheduled_at = max(
                now, cooldown or now, original.throttled_until or now,
                latest_failure + timedelta(minutes=RETRY_BACKOFF_MINUTES[0]),
            )
            if any(rate_limited_delivery(delivery) for _, delivery in failed):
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

    async def reserve_campaign_delivery(
        self, campaign_id: int, run_id: int, worker_token: str, delivery_id: int, phone: str
    ) -> bool:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            if (
                not campaign or campaign.status != "running" or not run
                or run.campaign_id != campaign_id or run.worker_token != worker_token
                or not run.lease_until or run.lease_until <= datetime.now(UTC)
            ):
                return False
            recipient = await session.scalar(
                select(CampaignRecipient)
                .join(CampaignDelivery, CampaignDelivery.recipient_id == CampaignRecipient.id)
                .where(
                    CampaignDelivery.id == delivery_id,
                    CampaignDelivery.run_id == run_id,
                    CampaignDelivery.status == "pending",
                    CampaignRecipient.phone == phone,
                )
            )
            if recipient is None:
                return False
            template = await session.get(MessageTemplate, campaign.template_id, with_for_update={"read": True})
            if not template or template.status.upper() != "APPROVED":
                await session.execute(
                    update(CampaignDelivery)
                    .where(CampaignDelivery.id == delivery_id)
                    .values(status="failed", error="Template is no longer approved")
                )
                await session.commit()
                return False
            contact = await session.get(Contact, recipient.contact_id, with_for_update=True) if recipient.contact_id else None
            if not await self._contact_opted_in(session, contact, phone, lock=True):
                await session.execute(
                    update(CampaignDelivery)
                    .where(CampaignDelivery.id == delivery_id)
                    .values(status="failed", error="Contact is no longer opted in for this number")
                )
                await session.commit()
                return False
            eligible = True
            if campaign.retry_of_run_id:
                run_ids = await self._retry_run_ids(session, campaign.retry_of_run_id)
                rows = (await session.scalars(
                    select(CampaignDelivery)
                    .join(CampaignRecipient, CampaignRecipient.id == CampaignDelivery.recipient_id)
                    .where(CampaignDelivery.run_id.in_(run_ids), CampaignRecipient.phone == phone)
                    .order_by(CampaignDelivery.id)
                    .with_for_update(of=CampaignDelivery)
                )).all()
                eligible = bool(rows) and all(retryable_delivery(row) for row in rows)
            reservation = await session.scalar(
                update(CampaignDelivery)
                .where(
                    CampaignDelivery.id == delivery_id, CampaignDelivery.run_id == run_id,
                    CampaignDelivery.status == "pending",
                )
                .values(
                    status="sending" if eligible else "skipped",
                    error=None if eligible else "Previous delivery status makes this retry ineligible",
                    attempts=CampaignDelivery.attempts + int(eligible),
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
            cooldown = cooldown_until(await session.get(AppSetting, THROTTLE_SETTING))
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
            resumable_run = await session.scalar(
                select(CampaignRun)
                .where(
                    CampaignRun.campaign_id == campaign.id,
                    CampaignRun.status.in_(("paused", "running")),
                    CampaignRun.worker_token.is_(None),
                )
                .order_by(CampaignRun.run_number.desc())
                .limit(1)
            )
            token = str(uuid4())
            if resumable_run:
                campaign.status = "running"
                resumable_run.status = "running"
                resumable_run.finished_at = None
                resumable_run.worker_token = token
                resumable_run.lease_until = now + CAMPAIGN_LEASE
                await session.commit()
                campaign_id, run_id = campaign.id, resumable_run.id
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
                worker_token=token,
                lease_until=now + CAMPAIGN_LEASE,
            )
            session.add(run)
            await session.flush()
            await session.execute(
                pg_insert(CampaignDelivery).from_select(
                    ["run_id", "recipient_id"],
                    select(literal(run.id), CampaignRecipient.id).where(
                        CampaignRecipient.campaign_id == campaign.id
                    ),
                )
            )
            await session.commit()
            campaign_id, run_id = campaign.id, run.id
        return await self._campaign_workload(campaign_id, run_id)

    async def recover_stalled_campaigns(self) -> None:
        now = datetime.now(UTC)
        expired = or_(
            CampaignRun.lease_until <= now,
            and_(
                CampaignRun.lease_until.is_(None),
                Campaign.status == "running",
                CampaignRun.status == "running",
                Campaign.updated_at < now - timedelta(minutes=10),
            ),
        )
        async with self.database.session_factory() as session:
            rows = (await session.execute(
                select(Campaign, CampaignRun)
                .join(CampaignRun, CampaignRun.campaign_id == Campaign.id)
                .where(Campaign.status.in_(("running", "paused", "cancelled")), expired)
                .order_by(Campaign.id, CampaignRun.id)
                .with_for_update(of=Campaign, skip_locked=True)
                .limit(CAMPAIGN_BATCH_SIZE)
            )).all()
            for campaign, run in rows:
                await session.refresh(run)
                if run.lease_until and run.lease_until > now:
                    continue
                if not run.worker_token and (
                    campaign.status != "running" or run.status != "running"
                    or campaign.updated_at >= now - timedelta(minutes=10)
                ):
                    continue
                legacy_run = run.worker_token is None
                statuses = ("pending", "sending") if legacy_run else ("sending",)
                await session.execute(
                    update(CampaignDelivery)
                    .where(
                        CampaignDelivery.run_id == run.id,
                        CampaignDelivery.status.in_(statuses),
                    )
                    .values(
                        status="uncertain",
                        error="Worker interrupted. Verify delivery with Meta before retrying.",
                    )
                )
                await self._release_campaign_run(session, campaign, run)
            await session.commit()

    async def renew_campaign_lease(self, campaign_id: int, run_id: int, token: str) -> bool:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            now = datetime.now(UTC)
            if (
                not campaign or campaign.status != "running" or not run
                or run.campaign_id != campaign_id or run.worker_token != token
                or not run.lease_until or run.lease_until <= now
            ):
                return False
            run.lease_until = now + CAMPAIGN_LEASE
            await session.commit()
            return True

    async def _skip_pending_campaign_deliveries(self, session: Any, run_id: int) -> None:
        await session.execute(
            update(CampaignDelivery)
            .where(CampaignDelivery.run_id == run_id, CampaignDelivery.status == "pending")
            .values(status="skipped", error="Campaign cancelled before sending")
        )

    async def _release_campaign_run(self, session: Any, campaign: Campaign, run: CampaignRun) -> None:
        run.worker_token = None
        run.lease_until = None
        if campaign.status == "cancelled":
            await self._skip_pending_campaign_deliveries(session, run.id)
            run.status = "cancelled"
            run.finished_at = datetime.now(UTC)
        elif campaign.status == "paused":
            run.status = "paused"
        else:
            campaign.status = "scheduled"
            campaign.scheduled_at = datetime.now(UTC)
            run.status = "running"
        await self._refresh_campaign_counts(session, campaign.id)

    async def yield_campaign_run(
        self, campaign_id: int, run_id: int, token: str, *,
        interrupted: bool = False, retry_after: int = 0,
    ) -> None:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            if not campaign or not run or run.campaign_id != campaign_id or run.worker_token != token:
                return
            if interrupted:
                await session.execute(
                    update(CampaignDelivery)
                    .where(CampaignDelivery.run_id == run_id, CampaignDelivery.status == "sending")
                    .values(status="uncertain", error="Worker interrupted. Verify delivery with Meta.")
                )
            await self._release_campaign_run(session, campaign, run)
            if retry_after and campaign.status == "scheduled":
                campaign.scheduled_at = datetime.now(UTC) + timedelta(seconds=retry_after)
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
                    .limit(CAMPAIGN_BATCH_SIZE)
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
            if wa_message_id:
                await lock_message_receipt(session, wa_message_id)
            row = await session.get(CampaignDelivery, delivery_id)
            if not row:
                return
            run = await session.get(CampaignRun, row.run_id)
            if run:
                await session.get(Campaign, run.campaign_id, with_for_update=True)
                await session.refresh(run)
            row = await session.get(
                CampaignDelivery, delivery_id, with_for_update=True, populate_existing=True
            )
            if not row:
                return
            # A successful acceptance commit may have completed even if its caller
            # lost the database response. Never downgrade that durable result.
            if row.status not in {"pending", "sending", "uncertain"}:
                if status == "accepted" and row.wa_message_id == wa_message_id:
                    row.rendered_parameters = parameters or []
                    await session.commit()
                return
            if row.status == "uncertain" and (status != "accepted" or not wa_message_id):
                return
            if row.status == "pending" and status == "accepted":
                row.attempts += 1
            if status == "accepted" and wa_message_id:
                receipt = await session.get(EarlyMessageReceipt, wa_message_id)
                if receipt is not None:
                    status = receipt.status
                    error = receipt.error
                    meta_error_code = receipt.meta_error_code
                    row.meta_error_subcode = receipt.meta_error_subcode
                    if status == "delivered":
                        row.delivered_at = receipt.received_at
                    elif status == "read":
                        row.read_at = receipt.received_at
            row.status = status
            row.wa_message_id = wa_message_id
            row.rendered_parameters = parameters or []
            row.error = error
            row.meta_error_code = meta_error_code
            if wa_message_id:
                row.accepted_at = datetime.now(UTC)
            if run:
                await self._refresh_campaign_counts(session, run.campaign_id)
                await self._reconcile_finished_run(session, run)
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

    async def _reconcile_finished_run(self, session: Any, run: CampaignRun) -> None:
        if not run.finished_at or run.status not in {
            "completed", "completed_with_failures", "failed", "needs_review",
        }:
            return
        counts = dict((await session.execute(
            select(CampaignDelivery.status, func.count(CampaignDelivery.id))
            .where(CampaignDelivery.run_id == run.id)
            .group_by(CampaignDelivery.status)
        )).all())
        run.status = campaign_outcome(counts)
        run.failed_count = counts.get("failed", 0)
        run.sent_count = sum(counts.get(item, 0) for item in ("accepted", "sent", "delivered", "read"))
        campaign = await session.get(Campaign, run.campaign_id)
        if campaign and campaign.completed_at == run.finished_at:
            campaign.status = run.status

    async def finish_campaign_run(self, campaign_id: int, run_id: int, token: str) -> None:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            if not campaign or not run or run.campaign_id != campaign_id or run.worker_token != token:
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
            if counts.get("sending"):
                await session.execute(
                    update(CampaignDelivery)
                    .where(CampaignDelivery.run_id == run_id, CampaignDelivery.status == "sending")
                    .values(status="uncertain", error="Send result is unresolved. Verify delivery with Meta.")
                )
                counts["uncertain"] = counts.get("uncertain", 0) + counts.pop("sending")
            if campaign.status != "running" or counts.get("pending"):
                await self._release_campaign_run(session, campaign, run)
                await session.commit()
                return
            outcome = campaign_outcome(counts)
            run.status = outcome
            run.worker_token = None
            run.lease_until = None
            run.finished_at = datetime.now(UTC)
            run.sent_count = sum(
                counts.get(value, 0) for value in ("accepted", "sent", "delivered", "read")
            )
            run.failed_count = counts.get("failed", 0)
            campaign.last_run_at = run.finished_at
            await self._refresh_campaign_counts(session, campaign_id)
            if campaign.schedule_type == "once":
                campaign.status = outcome
                campaign.completed_at = run.finished_at
            else:
                increment = timedelta(days=1 if campaign.schedule_type == "daily" else 7)
                next_at = run.scheduled_for + increment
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
        token: str,
    ) -> None:
        async with self.database.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            run = await session.get(CampaignRun, run_id)
            if not campaign or not run or run.campaign_id != campaign_id or run.worker_token != token:
                return
            if campaign.status != "running":
                await self._release_campaign_run(session, campaign, run)
                await session.commit()
                return
            campaign.status = "failed"
            run.status = "failed"
            run.finished_at = datetime.now(UTC)
            run.worker_token = None
            run.lease_until = None
            await session.execute(
                update(CampaignDelivery)
                .where(CampaignDelivery.run_id == run_id, CampaignDelivery.status == "pending")
                .values(status="failed", error=error)
            )
            await session.flush()
            await self._refresh_campaign_counts(session, campaign_id)
            await session.commit()
