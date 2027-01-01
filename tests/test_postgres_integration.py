import hashlib
import hmac
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from functools import partial
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from mechman_bot.config import Settings
from mechman_bot.web import create_app

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not configured")
def test_postgres_auth_booking_and_calendar_api(tmp_path) -> None:
    settings = Settings(
        database_url=DATABASE_URL,
        public_booking_url="https://crm.example.com/book",
        frontend_origin="https://crm.example.com",
        jwt_secret="integration-secret-that-is-at-least-32-chars",
        jwt_expire_minutes=720,
        admin_username="admin",
        admin_password="integration-password",
        meeting_duration_minutes=60,
        log_level="INFO",
        meta_access_token="",
        meta_phone_number_id="1395187090344267",
        meta_waba_id="29459993996925480",
        meta_api_version="v26.0",
        meta_webhook_verify_token="verify-token",
        meta_app_secret="app-secret",
        campaign_poll_seconds=5,
        media_root=str(tmp_path / "media"),
    )
    with TestClient(create_app(settings)) as client:
        ready = client.get("/readyz", headers={"X-Request-ID": "integration-ready"})
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready", "database": "ok"}
        assert ready.headers["X-Request-ID"] == "integration-ready"

        login = client.post(
            "/api/auth/login", json={"username": "admin", "password": "integration-password"}
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        wrong_password = client.post(
            "/api/auth/change-password",
            headers=headers,
            json={
                "current_password": "wrong-password",
                "new_password": "replacement-password",
                "confirm_password": "replacement-password",
            },
        )
        assert wrong_password.status_code == 400

        changed = client.post(
            "/api/auth/change-password",
            headers=headers,
            json={
                "current_password": "integration-password",
                "new_password": "replacement-password",
                "confirm_password": "replacement-password",
            },
        )
        assert changed.status_code == 200
        assert "access_token" in changed.json()
        # The pre-change token must be rejected immediately after password rotation.
        assert client.get("/api/auth/me", headers=headers).status_code == 401
        relogin = client.post(
            "/api/auth/login", json={"username": "admin", "password": "replacement-password"}
        )
        assert relogin.status_code == 200
        headers = {"Authorization": f"Bearer {relogin.json()['access_token']}"}

        meeting_day = date.today() + timedelta(days=2)
        while meeting_day.weekday() == 6:
            meeting_day += timedelta(days=1)
        booking = client.post(
            "/api/public/meetings",
            json={
                "name": "Integration Contact",
                "phone": "919999999991",
                "email": "integration@example.com",
                "meeting_date": meeting_day.isoformat(),
                "start_time": "09:00",
                "interest": "PowerMill",
                "purpose": "5-axis demo",
            },
        )
        assert booking.status_code == 201, booking.text
        duplicate_booking = client.post(
            "/api/public/meetings",
            json={
                "name": "Other Contact",
                "phone": "919999999992",
                "email": "other@example.com",
                "meeting_date": meeting_day.isoformat(),
                "start_time": "09:00",
            },
        )
        assert duplicate_booking.status_code == 409
        concurrent_payload = {
            "name": "Concurrent Contact",
            "phone": "919999999993",
            "email": "concurrent@example.com",
            "meeting_date": meeting_day.isoformat(),
            "start_time": "11:00",
        }
        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(
                executor.map(
                    lambda _: (
                        client.post("/api/public/meetings", json=concurrent_payload).status_code
                    ),
                    range(2),
                )
            )
        assert sorted(statuses) == [201, 409]
        meeting_id = booking.json()["meeting_id"]
        updated = client.patch(
            f"/api/meetings/{meeting_id}",
            headers=headers,
            json={"status": "completed", "lead_stage": "qualified"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["status"] == "completed"
        assert len(updated.json()["history"]) >= 2
        repo = client.app.state.repository
        client.portal.call(
            repo.record_notification_failure,
            {"id": meeting_id, "phone": "919999999991"},
            "reminder:60",
            "Reminder",
            "Test failure",
        )
        deliveries = client.get("/api/settings/notifications/deliveries", headers=headers).json()
        assert any(
            row["status"] == "failed" and row["error"] == "Test failure" for row in deliveries
        )
        client.portal.call(
            partial(
                repo.add_delivery,
                meeting_id=meeting_id,
                notification_key="reminder:60",
                recipient="919999999991",
                message="Reminder",
                status="accepted",
                wa_message_id="wamid.test",
            )
        )
        deliveries = client.get("/api/settings/notifications/deliveries", headers=headers).json()
        assert any(row["status"] == "accepted" and row["error"] is None for row in deliveries)

        meetings = client.get("/api/meetings", headers=headers)
        assert meetings.status_code == 200, meetings.text
        assert any(row["name"] == "Integration Contact" for row in meetings.json())

        contacts = client.get("/api/crm/contacts", headers=headers)
        assert contacts.status_code == 200
        assert any(row["phone"] == "919999999991" for row in contacts.json())
        contact = next(row for row in contacts.json() if row["phone"] == "919999999991")
        assert contact["lead_stage"] == "qualified"
        paged = client.get("/api/crm/contacts?page=1&page_size=1", headers=headers)
        assert paged.status_code == 200
        assert len(paged.json()["items"]) == 1
        assert paged.json()["total"] >= 1
        created_contact = client.post(
            "/api/crm/contacts",
            headers=headers,
            json={
                "name": "Manual Contact",
                "phone": "9876543200",
                "city": "Vadodara",
            },
        )
        assert created_contact.status_code == 201, created_contact.text
        assert created_contact.json()["phone"] == "919876543200"
        edited_contact = client.put(
            f"/api/crm/contacts/{created_contact.json()['id']}",
            headers=headers,
            json={
                "name": "Manual Contact",
                "phone": "919876543200",
                "company": "Example Ltd",
                "lead_stage": "proposal",
            },
        )
        assert edited_contact.status_code == 200, edited_contact.text
        assert edited_contact.json()["lead_stage"] == "proposal"
        complete_lead = client.put(
            f"/api/crm/contacts/{created_contact.json()['id']}",
            headers=headers,
            json={
                "name": "Manual Contact",
                "phone": "919876543200",
                "company": "Example Ltd",
                "lead_stage": "proposal",
                "lead_status": "completed",
            },
        )
        assert complete_lead.status_code == 200, complete_lead.text
        assert complete_lead.json()["lead_status"] == "completed"
        imported = client.post(
            "/api/crm/contacts/import",
            headers=headers,
            json={
                "rows": [
                    {"name": "Duplicate Contact", "phone": "9876543200"},
                    {"name": "Imported Contact", "phone": "9876543201"},
                ]
            },
        )
        assert imported.status_code == 200, imported.text
        assert imported.json() == {"added": 1, "duplicates": 1}
        consent = client.put(
            f"/api/crm/contact-consent/{contact['id']}",
            headers=headers,
            json={
                "status": "opted_in",
                "source": "integration booking form",
                "captured_at": "2027-01-01T10:00:00+05:30",
            },
        )
        assert consent.status_code == 200, consent.text
        assert consent.json()["consent_status"] == "opted_in"

        audience = client.post(
            "/api/audiences",
            headers=headers,
            json={
                "name": "Integration web leads",
                "list_type": "static",
                "member_ids": [contact["id"]],
            },
        )
        assert audience.status_code == 201, audience.text
        assert audience.json()["recipient_count"] == 1

        client.app.state.waba.list_meta_templates = AsyncMock(
            return_value=[
                {
                    "id": "meta-template-1",
                    "name": "integration_campaign",
                    "status": "APPROVED",
                    "language": "en_US",
                    "category": "MARKETING",
                    "components": [
                        {
                            "type": "BODY",
                            "text": "Hello {{1}}, this is an integration campaign.",
                            "example": {"body_text": [["Asha"]]},
                        }
                    ],
                }
            ]
        )
        synced = client.post("/api/templates/sync", headers=headers)
        assert synced.status_code == 200, synced.text
        template = next(
            row
            for row in client.get("/api/templates", headers=headers).json()
            if row["name"] == "integration_campaign"
        )
        audience_payload = {
            "name": "Audience snapshot",
            "template_id": template["id"],
            "source_type": "list",
            "list_id": audience.json()["id"],
            "scheduled_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "parameter_mapping": ["name"],
        }
        idempotent_headers = {**headers, "Idempotency-Key": "integration-audience-campaign-1"}
        audience_campaign = client.post(
            "/api/campaigns", headers=idempotent_headers, json=audience_payload
        )
        assert audience_campaign.status_code == 201, audience_campaign.text
        duplicate_campaign = client.post(
            "/api/campaigns", headers=idempotent_headers, json=audience_payload
        )
        assert duplicate_campaign.status_code == 201, duplicate_campaign.text
        assert duplicate_campaign.json()["id"] == audience_campaign.json()["id"]
        snapshot = client.get(
            f"/api/campaigns/{audience_campaign.json()['id']}", headers=headers
        ).json()
        assert len(snapshot["recipients"]) == 1
        assert snapshot["recipients"][0]["variables"]["name"] == "Integration Contact"
        client.put(
            f"/api/crm/contact-consent/{contact['id']}",
            headers=headers,
            json={"status": "opted_out"},
        )
        refused = client.post(
            "/api/campaigns",
            headers={**headers, "Idempotency-Key": "integration-optout-campaign-1"},
            json={
                "name": "Opt out protection",
                "template_id": template["id"],
                "source_type": "paste",
                "recipients": [{"phone": contact["phone"], "variables": {"name": "Contact"}}],
                "consent_confirmed": True,
                "consent_source": "test",
                "consent_captured_at": datetime.now(UTC).isoformat(),
                "consent_evidence": "integration test evidence",
                "scheduled_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                "parameter_mapping": ["name"],
            },
        )
        assert refused.status_code == 422, refused.text
        assert (
            client.get(f"/api/crm/contacts/{contact['id']}", headers=headers).json()[
                "consent_status"
            ]
            == "opted_out"
        )
        async def send_campaign_template(*args, before_send, **kwargs):
            return "wamid.campaign.integration" if await before_send() else None

        client.app.state.waba.send_template = AsyncMock(side_effect=send_campaign_template)
        campaign = client.post(
            "/api/campaigns",
            headers={**headers, "Idempotency-Key": "integration-waba-campaign-1"},
            json={
                "name": "Integration WABA campaign",
                "template_id": template["id"],
                "source_type": "paste",
                "recipients": [
                    {
                        "phone": "919777777777",
                        "name": "Asha",
                        "variables": {"name": "Asha", "phone": "919777777777"},
                    }
                ],
                "consent_confirmed": True,
                "consent_source": "integration opt-in",
                "consent_captured_at": datetime.now(UTC).isoformat(),
                "consent_evidence": "integration test evidence",
                "schedule_type": "once",
                "scheduled_at": (datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
                "parameter_mapping": ["name"],
                "throttle_seconds": 0,
            },
        )
        assert campaign.status_code == 201, campaign.text
        campaign_id = campaign.json()["id"]
        campaign_detail = None
        for _ in range(15):
            campaign_detail = client.get(f"/api/campaigns/{campaign_id}", headers=headers).json()
            if campaign_detail["status"] == "completed":
                break
            time.sleep(0.5)
        assert campaign_detail is not None
        assert campaign_detail["status"] == "completed"
        assert campaign_detail["sent_count"] == 1
        assert campaign_detail["deliveries"][0]["status"] == "accepted"
        client.app.state.waba.send_template.assert_awaited_once()
        client.portal.call(repo.update_message_status, "wamid.campaign.integration", "read")
        client.portal.call(repo.update_message_status, "wamid.campaign.integration", "delivered")
        monotonic_detail = client.get(f"/api/campaigns/{campaign_id}", headers=headers).json()
        assert monotonic_detail["deliveries"][0]["status"] == "read"

        async def verify_retry_after_rate_limit() -> None:
            from sqlalchemy import select

            from mechman_bot.database import AppSetting, Campaign, CampaignDelivery, CampaignRun

            async with repo.database.session_factory() as session:
                original = await session.get(Campaign, campaign_id)
                delivery = await session.get(CampaignDelivery, monotonic_detail["deliveries"][0]["id"])
                # Reset this synthetic delivery to the state before a Meta callback.
                delivery.wa_message_id = None
                delivery.status = "pending"
                delivery.read_at = None
                delivery.delivered_at = None
                original.status = "completed"
                await session.commit()

            await repo.update_message_status(
                "wamid.synthetic.rate-limit", "failed", "Throughput limited", 130429,
                campaign_delivery_id=delivery.id,
            )
            await repo.mark_campaign_delivery(delivery.id, "accepted", wa_message_id="wamid.synthetic.rate-limit")
            retry = await repo.retry_failed_campaign(campaign_id, "admin")
            duplicate = await repo.retry_failed_campaign(campaign_id, "admin")
            assert retry["id"] == duplicate["id"]
            assert retry["throttle_seconds"] == 10
            assert retry["scheduled_at"] > datetime.now(UTC) + timedelta(minutes=14)
            assert await repo.claim_due_campaign() is None
            async with repo.database.session_factory() as session:
                setting = await session.get(AppSetting, "waba_throttle")
                setting.value = {"until": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(), "level": 0}
                await session.commit()
            await repo.trip_waba_throttle("Repeated limit")
            async with repo.database.session_factory() as session:
                setting = await session.get(AppSetting, "waba_throttle")
                assert setting.value["level"] == 1
                assert datetime.fromisoformat(setting.value["until"]) > datetime.now(UTC) + timedelta(minutes=29)
                await session.delete(setting)
                retry_row = await session.get(Campaign, retry["id"])
                retry_row.scheduled_at = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()

            workload = await repo.claim_due_campaign()
            assert workload["campaign"]["id"] == retry["id"]
            queued = workload["deliveries"][0]
            await repo.update_message_status("wamid.synthetic.rate-limit", "delivered")
            token = workload["run"]["worker_token"]
            assert not await repo.reserve_campaign_delivery(
                retry["id"], workload["run"]["id"], token, queued["delivery_id"], queued["phone"]
            )
            async with repo.database.session_factory() as session:
                skipped = await session.get(CampaignDelivery, queued["delivery_id"])
                assert skipped.status == "skipped"
                assert await session.scalar(
                    select(CampaignRun.id).where(CampaignRun.id == skipped.run_id)
                ) == workload["run"]["id"]
            await repo.finish_campaign_run(retry["id"], workload["run"]["id"], token)

        client.portal.call(verify_retry_after_rate_limit)
        archived = client.delete(
            f"/api/campaigns/{campaign_id}",
            headers=headers,
            params={"confirm_name": "Integration WABA campaign"},
        )
        assert archived.status_code == 200, archived.text
        assert not any(
            row["id"] == campaign_id for row in client.get("/api/campaigns", headers=headers).json()
        )
        archived_detail = client.get(f"/api/campaigns/{campaign_id}", headers=headers).json()
        assert archived_detail["archived_at"]
        assert any(event["action"] == "archive" for event in archived_detail["events"])

        webhook_payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "contacts": [
                                    {"wa_id": "919888888888", "profile": {"name": "Takeover Test"}}
                                ],
                                "messages": [
                                    {
                                        "from": "919888888888",
                                        "id": "wamid.integration.takeover",
                                        "timestamp": "1793630000",
                                        "type": "text",
                                        "text": {"body": "Need human help"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }
        webhook_body = json.dumps(webhook_payload).encode()
        webhook_signature = hmac.new(b"app-secret", webhook_body, hashlib.sha256).hexdigest()
        webhook = client.post(
            "/webhook",
            content=webhook_body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": f"sha256={webhook_signature}",
            },
        )
        assert webhook.status_code == 200
        conversations = client.get("/api/conversations", headers=headers)
        conversation = next(row for row in conversations.json() if row["phone"] == "919888888888")
        takeover = client.post(
            f"/api/conversations/{conversation['id']}/take-over", headers=headers
        )
        assert takeover.status_code == 200
        assert takeover.json()["is_taken_over"] is True
        returned = client.post(
            f"/api/conversations/{conversation['id']}/return-to-bot", headers=headers
        )
        assert returned.status_code == 200
        assert returned.json()["is_taken_over"] is False
