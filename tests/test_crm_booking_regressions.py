import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from mechman_bot.api import IST, build_router
from mechman_bot.auth import create_access_token
from mechman_bot.config import Settings
from mechman_bot.database import Database
from mechman_bot.repository import CRMRepository

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not configured"),
]


@pytest_asyncio.fixture
async def crm(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    monkeypatch.setenv("JWT_SECRET", "regression-testing-key-with-sufficient-length")
    settings = Settings.from_environment()
    db = Database(settings)
    await db.create_schema()
    repository = CRMRepository(db)
    await repository.seed("regression_admin", "unused-test-hash")
    user = await repository.get_user_by_username("regression_admin")
    token = create_access_token(user["id"], "admin", settings)
    application = FastAPI()
    application.include_router(build_router(settings, repository, AsyncMock()))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            yield repository, client
    finally:
        await db.dispose()


async def test_meeting_writes_preserve_and_protect_current_contact_stage(crm):
    repo, client = crm
    contact_payload = {"name": "CRM pipeline contact", "phone": "919877660041", "lead_stage": "won"}
    contact = await repo.save_contact(contact_payload)
    start = datetime.now(UTC) + timedelta(days=65)
    created = await client.post("/api/meetings", json={
        "name": contact_payload["name"], "phone": contact_payload["phone"],
        "start_at": start.isoformat(), "end_at": (start + timedelta(hours=1)).isoformat(),
    })
    assert created.status_code == 201
    assert created.json()["lead_stage"] == "won"
    assert created.json()["contact_lead_stage"] == "won"
    assert (await repo.get_contact(contact["id"]))["lead_stage"] == "won"

    meeting_url = f"/api/meetings/{created.json()['id']}"
    await repo.save_contact({**contact_payload, "lead_stage": "qualified"}, contact["id"])
    stale_save = await client.patch(meeting_url, json={"notes": "History", "lead_stage": "won"})
    assert stale_save.status_code == 200
    assert stale_save.json()["contact_lead_stage"] == "qualified"
    concurrent_change = await client.patch(meeting_url, json={
        "lead_stage": "proposal", "expected_contact_lead_stage": "won",
    })
    assert concurrent_change.status_code == 409
    actual_change = await client.patch(meeting_url, json={
        "lead_stage": "proposal", "expected_contact_lead_stage": "qualified",
    })
    assert actual_change.status_code == 200
    assert (await repo.get_contact(contact["id"]))["lead_stage"] == "proposal"


async def test_public_booking_keeps_contact_details_and_requires_an_available_grid_slot(crm):
    repo, client = crm
    contact = await repo.save_contact({
        "name": "Existing CRM Contact", "email": "crm@example.com", "phone": "919877660042",
    })
    booking_day = datetime.now(IST).date() + timedelta(days=10)
    while booking_day.weekday() == 6:
        booking_day += timedelta(days=1)
    payload = {
        "name": "Booking form name", "email": "booking@example.com", "phone": contact["phone"],
        "meeting_date": booking_day.isoformat(), "start_time": "09:15",
    }
    assert (await client.post("/api/public/meetings", json=payload)).status_code == 422
    too_late = (booking_day + timedelta(days=70)).isoformat()
    assert (await client.get("/api/public/slots", params={"date": too_late})).json() == []
    assert (await client.post("/api/public/meetings", json={
        **payload, "meeting_date": too_late, "start_time": "09:00",
    })).status_code == 422
    booked = await client.post("/api/public/meetings", json={**payload, "start_time": "09:00"})
    assert booked.status_code == 201
    meeting = await repo.get_meeting(booked.json()["meeting_id"])
    assert (meeting["name"], meeting["email"]) == (payload["name"], payload["email"])
    saved_contact = await repo.get_contact(contact["id"])
    assert (saved_contact["name"], saved_contact["email"]) == ("Existing CRM Contact", "crm@example.com")


async def test_phone_change_resets_consent_and_blocks_stale_consent_and_delivery(crm):
    repo, client = crm
    payload = {"name": "Consent regression contact", "phone": "9877660043"}
    contact = await repo.save_contact(payload)
    consent_api = f"/api/crm/contact-consent/{contact['id']}"
    consent_payload = {
        "status": "opted_in", "source": "fixture", "captured_at": datetime.now(UTC).isoformat(),
    }
    opt_in = await client.put(consent_api, json={**consent_payload, "expected_phone": payload["phone"]})
    assert opt_in.status_code == 200

    alias = "91" + payload["phone"]
    corrected = await client.put(f"/api/crm/contacts/{contact['id']}", json={**payload, "phone": alias})
    assert corrected.status_code == 200
    assert await repo.contact_opted_in(contact["id"], alias)

    replacement_phone = "919877660044"
    changed = await client.put(
        f"/api/crm/contacts/{contact['id']}", json={**payload, "phone": replacement_phone},
    )
    assert changed.status_code == 200
    assert not await repo.contact_opted_in(contact["id"], replacement_phone)
    assert not await repo.contact_opted_in(contact["id"], alias)
    current = await repo.get_contact(contact["id"])
    assert current["consent_status"] == "unknown"
    assert current["consent_source"] is None
    assert current["consent_captured_at"] is None
    stale_consent = await client.put(consent_api, json={**consent_payload, "expected_phone": alias})
    assert stale_consent.status_code == 409
    fresh_consent = await client.put(consent_api, json={
        **consent_payload, "expected_phone": replacement_phone,
    })
    assert fresh_consent.status_code == 200
    assert await repo.contact_opted_in(contact["id"], replacement_phone)
    assert not await repo.contact_opted_in(contact["id"], alias)
