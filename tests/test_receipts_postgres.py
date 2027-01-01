import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, select, update

from mechman_bot.api import build_router
from mechman_bot.auth import create_access_token, hash_password
from mechman_bot.config import Settings
from mechman_bot.database import BotReplyJob, Database
from mechman_bot.notifications import NotificationScheduler
from mechman_bot.repository import CRMRepository
from mechman_bot.waba import WABAError
from mechman_bot.webhook import WebhookProcessor

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not configured"),
]


async def test_inbox_preview_uses_one_query_and_history_uses_a_stable_cursor(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    db = Database(Settings.from_environment())
    await db.create_schema()
    repo = CRMRepository(db)
    try:
        conversation = await repo.upsert_conversation("919876541099")
        conversation_id = conversation["id"]
        timestamps = [datetime.now(UTC) + timedelta(seconds=n) for n in range(4)]
        messages = []
        for index, timestamp in enumerate(timestamps):
            messages.append(await repo.add_message(
                conversation_id, direction="inbound", body=f"Cursor test {index}",
                sender="customer", occurred_at=timestamp,
            ))
        latest = await repo.list_messages(conversation_id, limit=2)
        await repo.add_message(
            conversation_id, direction="inbound", body="Cursor test latest", sender="customer",
            occurred_at=timestamps[-1] + timedelta(seconds=1),
        )
        earlier = await repo.list_messages(conversation_id, limit=2, before_id=latest[0]["id"])
        assert [item["id"] for item in earlier] == [item["id"] for item in messages[:2]]
        statements = []

        def count_sql(_connection, _cursor, statement, *_):
            statements.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", count_sql)
        result = await repo.list_conversations("Cursor test", limit=10)
        assert result[0]["last_message"] == "Cursor test latest"
        assert len(statements) == 1
    finally:
        await db.dispose()


async def test_workers_claim_one_notification_and_preserve_early_receipt(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    db = Database(Settings.from_environment())
    await db.create_schema()
    try:
        first = CRMRepository(db)
        second = CRMRepository(db)
        phone = "919876540091"
        conversation = await first.upsert_conversation(phone)
        await first.add_message(
            conversation["id"], direction="inbound", body="Synthetic", sender="customer",
            wa_message_id="wamid.receipt.inbound",
        )
        start = datetime.now(UTC) + timedelta(days=30)
        meeting = await first.create_meeting({
            "name": "Synthetic", "phone": phone, "purpose": "Test",
            "start_at": start, "end_at": start + timedelta(minutes=30), "status": "scheduled",
        })
        meeting["slot_revision"] = 0
        in_flight = asyncio.Event()
        finish_send = asyncio.Event()
        message_id = "wamid.receipt.reminder"

        async def provider_send(*args, before_send):
            if not await before_send():
                return None
            in_flight.set()
            await finish_send.wait()
            return message_id

        waba = AsyncMock()
        waba.send_text.side_effect = provider_send
        workers = [NotificationScheduler(first, waba), NotificationScheduler(second, waba)]
        task = asyncio.create_task(workers[0]._send(meeting, "reminder", "Reminder"))
        try:
            await asyncio.wait_for(in_flight.wait(), timeout=5)
            assert await workers[1]._send(meeting, "reminder", "Reminder") is False
            await second.update_message_status(message_id, "delivered")
        finally:
            finish_send.set()
            assert await asyncio.wait_for(task, timeout=5) is True

        await second.update_message_status(message_id, "sent")
        assert waba.send_text.await_count == 2
        deliveries = [
            row for row in await first.list_deliveries() if row["meeting_id"] == meeting["id"]
        ]
        assert [row["status"] for row in deliveries] == ["delivered"]
        messages = await first.list_messages(conversation["id"])
        assert [row["status"] for row in messages if row["wa_message_id"] == message_id] == ["delivered"]

        async def unknown_send(*args, before_send):
            if not await before_send():
                return None
            raise WABAError("Unclear send outcome", outcome_unknown=True)

        await first.update_meeting(
            meeting["id"], {"start_at": start + timedelta(days=1), "end_at": start + timedelta(days=1, minutes=30)},
            "tester",
        )
        candidates = await first.notification_candidates(
            "reminder", start, start + timedelta(days=1, minutes=1)
        )
        meeting = next(row for row in candidates if row["id"] == meeting["id"])
        waba.send_text.side_effect = unknown_send
        with pytest.raises(WABAError):
            await workers[0]._send(meeting, "reminder", "Reminder")
        assert await workers[1]._send(meeting, "reminder", "Reminder") is False
        assert waba.send_text.await_count == 4
    finally:
        await db.dispose()


async def test_ordinary_receipt_and_insert_are_safe_in_either_order(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    db = Database(Settings.from_environment())
    await db.create_schema()
    try:
        first = CRMRepository(db)
        second = CRMRepository(db)
        conversation = await first.upsert_conversation("919876540092")
        conversation_id = conversation["id"]
        await second.update_message_status("wamid.receipt.early", "failed", "Rejected")
        early = await first.add_message(
            conversation_id, direction="outbound", body="Synthetic", sender="admin",
            status="accepted", wa_message_id="wamid.receipt.early",
        )
        assert early["status"] == "failed"
        assert early["metadata_json"]["error"] == "Rejected"

        now = datetime.now(UTC)
        concurrent_id = "wamid.receipt.concurrent"
        await asyncio.wait_for(asyncio.gather(
            first.add_message(
                conversation_id, direction="outbound", body="Synthetic", sender="admin",
                status="accepted", wa_message_id=concurrent_id, occurred_at=now,
            ),
            second.update_message_status(concurrent_id, "read"),
        ), timeout=5)
        await second.update_message_status(concurrent_id, "sent")
        await first.add_message(
            conversation_id, direction="inbound", body="Delayed", sender="customer",
            occurred_at=now - timedelta(minutes=2),
        )
        messages = await first.list_messages(conversation_id)
        assert [row["status"] for row in messages if row["wa_message_id"] == concurrent_id] == ["read"]
        assert (await first.get_conversation(conversation_id))["last_message_at"] == now
    finally:
        await db.dispose()


async def test_same_manual_send_key_cannot_send_twice(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    monkeypatch.setenv("JWT_SECRET", "isolated-receipts-test-secret-minimum-32-chars")
    settings = Settings.from_environment()
    db = Database(settings)
    await db.create_schema()
    try:
        first = CRMRepository(db)
        second = CRMRepository(db)
        username = "manual-send-test-admin"
        await first.seed(username, hash_password("synthetic-password"))
        user = await first.get_user_by_username(username)
        conversation = await first.upsert_conversation("919876540093")
        conversation_id = conversation["id"]
        await first.set_takeover(conversation_id, True)
        await first.add_message(
            conversation_id, direction="inbound", body="Synthetic", sender="customer",
            wa_message_id="wamid.manual.inbound",
        )
        in_flight = asyncio.Event()
        finish_send = asyncio.Event()
        message_id = "wamid.manual.reply"

        async def provider_send(*args):
            in_flight.set()
            await finish_send.wait()
            return message_id

        waba = AsyncMock()
        waba.send_text.side_effect = provider_send
        app = FastAPI()
        app.include_router(build_router(settings, first, waba))
        path = f"/api/conversations/{conversation_id}/messages"
        headers = {
            "Authorization": f"Bearer {create_access_token(user['id'], user['role'], settings)}",
            "Idempotency-Key": "receipt-test-send-once",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            task = asyncio.create_task(client.post(path, headers=headers, json={"text": "Reply"}))
            try:
                await asyncio.wait_for(in_flight.wait(), timeout=5)
                duplicate = await client.post(path, headers=headers, json={"text": "Reply"})
                assert duplicate.status_code == 409
                await second.update_message_status(message_id, "delivered")
            finally:
                finish_send.set()
                response = await asyncio.wait_for(task, timeout=5)
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "delivered"
            repeated = await client.post(path, headers=headers, json={"text": "Reply"})
            assert repeated.status_code == 200
            assert repeated.json()["wa_message_id"] == message_id
            conflict = await client.post(path, headers=headers, json={"text": "Different reply"})
            assert conflict.status_code == 409
            waba.send_text.assert_awaited_once()

            headers["Idempotency-Key"] = "receipt-test-unknown"
            waba.send_text.side_effect = WABAError("Transport failure", outcome_unknown=True)
            unknown = await client.post(path, headers=headers, json={"text": "Second reply"})
            assert unknown.status_code == 502
            repeat_unknown = await client.post(path, headers=headers, json={"text": "Second reply"})
            assert repeat_unknown.status_code == 409
            assert waba.send_text.await_count == 2

            headers["Idempotency-Key"] = "receipt-test-definitely-rejected"
            waba.send_text.side_effect = [
                WABAError("Slow down", http_status=429, retry_after=10),
                "wamid.manual.after-cooldown",
            ]
            blocked = await client.post(path, headers=headers, json={"text": "Third reply"})
            assert blocked.status_code == 429
            assert blocked.headers["Retry-After"] == "10"
            retry = await client.post(path, headers=headers, json={"text": "Third reply"})
            assert retry.status_code == 200
            assert waba.send_text.await_count == 4
    finally:
        await db.dispose()


async def test_bot_jobs_survive_restart_and_serialize_concurrent_replies(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    settings = Settings.from_environment()
    db = Database(settings)
    await db.create_schema()
    first, second = CRMRepository(db), CRMRepository(db)
    phone = "919876541051"
    sending, finish = asyncio.Event(), asyncio.Event()
    sent = []

    async def send_text(destination, text, *, before_send):
        assert destination == phone
        assert await before_send()
        sent.append(text)
        if len(sent) == 1:
            sending.set()
            await finish.wait()
        return f"wamid.queue.outbound.{len(sent)}"

    provider = AsyncMock()
    provider.send_text.side_effect = send_text
    receiver = WebhookProcessor(settings, first, provider)
    worker = WebhookProcessor(settings, second, provider)

    def event_for(index):
        return {"entry": [{"changes": [{"value": {"messages": [{
            "id": f"wamid.queue.inbound.{index}", "from": phone, "type": "text",
            "timestamp": str(int(datetime.now(UTC).timestamp())), "text": {"body": "1"},
        }]}}]}]}

    try:
        await receiver.process(event_for(1))
        await receiver.process(event_for(1))
        await receiver.process(event_for(2))
        assert not sent
        task = asyncio.create_task(worker.process_next_reply())
        try:
            await asyncio.wait_for(sending.wait(), timeout=5)
            assert not await receiver.process_next_reply()
        finally:
            finish.set()
            assert await task

        assert await receiver.process_next_reply()
        assert len(sent) == 2
        assert "Which area" in sent[0]
        assert "What kind of work" in sent[1]
        assert not await worker.process_next_reply()

        await receiver.process(event_for(3))
        claimed = await second.claim_bot_reply()
        assert claimed["wa_message_id"] == "wamid.queue.inbound.3"
        async with db.session_factory() as session, session.begin():
            await session.execute(update(BotReplyJob).where(
                BotReplyJob.message_id == claimed["id"]
            ).values(claim_until=datetime.now(UTC) - timedelta(seconds=1)))
        assert not await worker.process_next_reply()
        async with db.session_factory() as session:
            job_status = await session.scalar(
                select(BotReplyJob.status).where(BotReplyJob.message_id == claimed["id"])
            )
        assert job_status == "review"
        messages = await first.list_messages(claimed["conversation_id"])
        interrupted = next(message for message in messages if message["id"] == claimed["id"])
        assert interrupted["bot_reply_status"] == "review"
        assert len(sent) == 2
    finally:
        await db.dispose()
