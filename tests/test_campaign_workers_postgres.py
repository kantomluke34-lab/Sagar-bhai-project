import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from mechman_bot.campaigns import CampaignScheduler
from mechman_bot.config import Settings
from mechman_bot.database import Campaign, CampaignDelivery, CampaignRun, Contact, Database
from mechman_bot.repository import CRMRepository
from mechman_bot.webhook import WebhookProcessor

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not configured"),
]


@pytest_asyncio.fixture
async def workers(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    db = Database(Settings.from_environment())
    await db.create_schema()
    first = CRMRepository(db)
    second = CRMRepository(db)
    provider = AsyncMock()
    try:
        yield db, first, second, [
            CampaignScheduler(first, provider, str(tmp_path)),
            CampaignScheduler(second, provider, str(tmp_path)),
        ], provider
    finally:
        await db.dispose()


async def seed_campaign(repo, count):
    template = await repo.create_template({
        "name": f"campaign_workers_{count}", "language": "en", "body": "Smoke test",
        "status": "APPROVED",
    })
    now = datetime.now(UTC)
    phones = [f"919881{count:02}{index:04}" for index in range(count)]
    campaign = await repo.create_campaign({
        "name": f"Campaign worker test {count}", "template_id": template["id"],
        "source_type": "paste", "scheduled_at": now - timedelta(seconds=1),
    }, [
        {"phone": phone, "consent_source": "synthetic", "consent_captured_at": now}
        for phone in phones
    ])
    return campaign["id"], phones


async def test_two_workers_pause_resume_and_early_receipts(workers):
    db, first, second, schedulers, provider = workers
    campaign_id, phones = await seed_campaign(first, 2)
    in_flight = asyncio.Event()
    resume_send = asyncio.Event()
    sends = []

    async def submit(phone, *args, before_send, campaign_delay, callback_data, **kwargs):
        assert campaign_delay == 10
        if not await before_send():
            return None
        sends.append(phone)
        message_id = f"wamid.campaign.worker.{phone}"
        if phone == phones[0]:
            in_flight.set()
            await resume_send.wait()
            # Older callback payload without an opaque delivery reference.
            await second.update_message_status(message_id, "delivered")
        else:
            await second.update_message_status(
                message_id, "read", campaign_delivery_id=int(callback_data.split(":")[1])
            )
        return message_id

    provider.send_template.side_effect = submit
    claimed = await asyncio.gather(first.claim_due_campaign(), second.claim_due_campaign())
    assert sum(workload is not None for workload in claimed) == 1
    active = claimed[0] or claimed[1]
    original_run_id = active["run"]["id"]
    task = asyncio.create_task(schedulers[0]._deliver(active))
    try:
        await asyncio.wait_for(in_flight.wait(), timeout=5)
        await second.set_campaign_status(campaign_id, "pause", "tester")
        assert await second.claim_due_campaign() is None
        await second.set_campaign_status(campaign_id, "resume", "tester")
        assert await second.claim_due_campaign() is None
    finally:
        resume_send.set()
        await asyncio.wait_for(task, timeout=5)

    detail = await first.get_campaign(campaign_id)
    assert sends == phones
    assert [run["id"] for run in detail["runs"]] == [original_run_id]
    assert [item["status"] for item in detail["deliveries"]] == ["delivered", "read"]
    assert [item["attempts"] for item in detail["deliveries"]] == [1, 1]
    assert detail["delivered_count"] == 2
    async with db.session_factory() as session:
        await session.execute(delete(Campaign).where(Campaign.id == campaign_id))
        await session.commit()


async def test_two_workers_continue_batch_and_quarantine_stale_attempt(workers):
    db, first, second, schedulers, provider = workers
    campaign_id, phones = await seed_campaign(first, 52)
    claimed = await first.claim_due_campaign()
    run = claimed["run"]
    assert len(claimed["deliveries"]) == 50
    first_delivery = claimed["deliveries"][0]
    reservation = (
        campaign_id, run["id"], run["worker_token"], first_delivery["delivery_id"], phones[0],
    )
    assert await first.reserve_campaign_delivery(*reservation)
    assert not await second.reserve_campaign_delivery(*reservation)
    async with db.session_factory() as session:
        row = await session.get(CampaignRun, run["id"])
        row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    await asyncio.gather(first.recover_stalled_campaigns(), second.recover_stalled_campaigns())
    workload = await second.claim_due_campaign()
    assert workload["run"]["id"] == run["id"]
    assert workload["run"]["worker_token"] != run["worker_token"]
    async with db.session_factory() as session:
        assert await session.scalar(
            select(CampaignDelivery.status).where(CampaignDelivery.id == first_delivery["delivery_id"])
        ) == "uncertain"
    assert not await first.reserve_campaign_delivery(*reservation)

    sends = []

    async def submit(phone, *args, before_send, **kwargs):
        if not await before_send():
            return None
        sends.append(phone)
        return f"wamid.campaign.batch.{phone}"

    provider.send_template.side_effect = submit
    await schedulers[1]._deliver(workload)
    assert sends == phones[1:51]
    last_batch = await first.claim_due_campaign()
    assert last_batch["run"]["id"] == run["id"]
    assert len(last_batch["deliveries"]) == 1
    await schedulers[0]._deliver(last_batch)
    detail = await first.get_campaign(campaign_id)
    assert sends == phones[1:]
    assert detail["status"] == "needs_review"
    assert detail["uncertain_count"] == 1
    assert len(detail["runs"]) == 1
    await first.mark_campaign_delivery(
        first_delivery["delivery_id"], "accepted", wa_message_id="wamid.campaign.late"
    )
    detail = await second.get_campaign(campaign_id)
    assert detail["status"] == "completed"
    assert detail["uncertain_count"] == 0
    async with db.session_factory() as session:
        await session.execute(delete(Campaign).where(Campaign.id == campaign_id))
        await session.commit()


async def test_campaign_send_reservation_rechecks_current_destination(workers):
    db, first, second, _, _ = workers
    campaign_id, phones = await seed_campaign(first, 1)
    claimed = await first.claim_due_campaign()
    delivery = claimed["deliveries"][0]
    async with db.session_factory() as session:
        contact = await session.get(Contact, delivery["contact_id"])
        contact.phone = "919876544333"
        await session.commit()

    assert not await second.reserve_campaign_delivery(
        campaign_id, claimed["run"]["id"], claimed["run"]["worker_token"],
        delivery["delivery_id"], phones[0],
    )
    detail = await first.get_campaign(campaign_id)
    assert detail["deliveries"][0]["status"] == "failed"
    assert detail["deliveries"][0]["attempts"] == 0
    async with db.session_factory() as session:
        await session.execute(delete(Campaign).where(Campaign.id == campaign_id))
        await session.commit()


async def test_marketing_stop_filters_saved_audience_and_blocks_queued_send(workers):
    db, first, second, _, provider = workers
    campaign_id, phones = await seed_campaign(first, 3)
    claimed = await first.claim_due_campaign()
    first_recipient = claimed["deliveries"][0]
    audience = await first.create_recipient_list({
        "name": "Consent smoke test", "list_type": "static",
        "member_ids": [first_recipient["contact_id"]],
    })
    assert audience["recipient_count"] == 1
    settings = Settings.from_environment()
    await WebhookProcessor(settings, second, provider).process({
        "entry": [{"id": settings.meta_waba_id, "changes": [{
            "field": "user_preferences",
            "value": {"user_preferences": [{
                "category": "marketing_messages", "value": "stop", "wa_id": phones[0],
            }]},
        }]}],
    })
    assert not await first.resolve_recipient_list(audience["id"])
    assert next(row for row in await first.list_recipient_lists() if row["id"] == audience["id"])["recipient_count"] == 0
    assert not await first.reserve_campaign_delivery(
        campaign_id, claimed["run"]["id"], claimed["run"]["worker_token"],
        first_recipient["delivery_id"], phones[0],
    )
    detail = await first.get_campaign(campaign_id, delivery_limit=1)
    assert detail["has_more_deliveries"]
    assert detail["deliveries"][0]["attempts"] == 0
    assert "recipients" not in detail
    assert await first.get_campaign(campaign_id, run_id=claimed["run"]["id"] + 90000) is None
    assert "deliveries" not in await first.get_campaign(campaign_id, summary=True)
    async with db.session_factory() as session:
        await session.execute(delete(Campaign).where(Campaign.id == campaign_id))
        await session.commit()


async def test_template_pause_webhook_wins_over_in_flight_sync(workers):
    _, first, second, _, provider = workers
    template_name = "template_approval_sync_race"
    template_id = "1234567890"
    initial_sync = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    settings = Settings.from_environment()
    processor = WebhookProcessor(settings, second, provider)

    async def sync(at, status):
        await first.update_template_from_meta(template_name, "en", {
            "meta_template_id": template_id, "status": status, "synced_at": at,
        })

    await sync(initial_sync, "APPROVED")
    template = next(row for row in await first.list_templates() if row["name"] == template_name)
    paused_at = initial_sync + timedelta(seconds=2)
    await processor.process({
        "entry": [{
            "id": settings.meta_waba_id,
            "time": int(paused_at.timestamp()),
            "changes": [{
                "field": "message_template_status_update",
                "value": {"message_template_id": template_id, "event": "PAUSED", "reason": "NONE"},
            }],
        }],
    })
    await sync(initial_sync + timedelta(seconds=1), "APPROVED")
    paused = await first.get_template(template["id"])
    assert paused["status"] == "PAUSED"
    assert paused["rejection_reason"] is None

    await sync(initial_sync + timedelta(seconds=3), "APPROVED")
    assert (await first.get_template(template["id"]))["status"] == "APPROVED"
