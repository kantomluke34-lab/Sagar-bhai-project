"""Unit tests for CRM Deals pipeline, Tasks, Global Search, Contact notes/assigned_to, and Public Booking."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mechman_bot.api import IST, build_router
from mechman_bot.auth import create_access_token
from mechman_bot.config import Settings
from mechman_bot.crm_deals_repository import (
    DEAL_STAGE_DEFAULT_PROB,
    _enrich_deal,
    _enrich_task,
    _escape_like,
)
from mechman_bot.database import Base, Contact, CRMTask, Deal


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "public_booking_url": "https://example.com/book",
        "frontend_origin": "https://example.com",
        "jwt_secret": "s" * 48,
        "jwt_expire_minutes": 60,
        "admin_username": "admin",
        "admin_password": "password-password",
        "meeting_duration_minutes": 60,
        "log_level": "INFO",
        "meta_access_token": "token",
        "meta_phone_number_id": "1395187090344267",
        "meta_waba_id": "29459993996925480",
        "meta_api_version": "v26.0",
        "meta_webhook_verify_token": "verify",
        "meta_app_secret": "secret",
        "dashboard_auth_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)


def _auth_users() -> dict[int, dict[str, Any]]:
    return {
        1: {
            "id": 1,
            "username": "admin",
            "full_name": "Mechman Admin",
            "role": "admin",
            "is_active": True,
            "token_version": 1,
        },
        2: {
            "id": 2,
            "username": "viewer",
            "full_name": "Read Only User",
            "role": "viewer",
            "is_active": True,
            "token_version": 1,
        },
    }


def _make_client(repository: Any, settings: Settings | None = None) -> tuple[TestClient, dict[str, str], dict[str, str]]:
    cfg = settings or _settings()
    app = FastAPI()
    app.include_router(build_router(cfg, repository, SimpleNamespace(configured=True)))
    client = TestClient(app)
    admin_headers = {
        "Authorization": f"Bearer {create_access_token(1, 'admin', cfg, token_version=1)}"
    }
    viewer_headers = {
        "Authorization": f"Bearer {create_access_token(2, 'viewer', cfg, token_version=1)}"
    }
    return client, admin_headers, viewer_headers


def _base_repo(**overrides: Any) -> SimpleNamespace:
    users = _auth_users()

    async def get_user_by_id(uid: int) -> dict[str, Any] | None:
        return users.get(uid)

    values: dict[str, Any] = {
        "get_user_by_id": AsyncMock(side_effect=get_user_by_id),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_deals_and_tasks_tables_registered_in_metadata() -> None:
    assert "deals" in Base.metadata.tables
    assert "crm_tasks" in Base.metadata.tables
    deal_cols = set(Deal.__table__.columns.keys())
    task_cols = set(CRMTask.__table__.columns.keys())
    assert {
        "id",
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
        "stage_entered_at",
        "notes",
        "created_at",
        "updated_at",
    }.issubset(deal_cols)
    assert {
        "id",
        "contact_id",
        "deal_id",
        "title",
        "task_type",
        "due_at",
        "priority",
        "status",
        "assigned_to",
        "completed_at",
        "created_at",
        "updated_at",
    }.issubset(task_cols)
    assert DEAL_STAGE_DEFAULT_PROB == {
        "new": 15,
        "qualified": 35,
        "demo_scheduled": 55,
        "proposal": 75,
        "won": 100,
        "lost": 0,
    }


def test_escape_like_and_enrichment_helpers() -> None:
    assert _escape_like(r"50%_off\test") == r"50\%\_off\\test"

    now = datetime.now(UTC)
    contact = Contact(id=10, name="Rohan Patel", phone="919876543210", company="Apex CNC")
    stale_deal = Deal(
        id=1,
        contact_id=10,
        title="PowerMill 5-axis",
        company="Apex CNC",
        product_line="Autodesk CAM",
        seat_count=3,
        value_inr=450000.0,
        stage="proposal",
        probability=75,
        stage_entered_at=now - timedelta(days=9),
    )
    enriched_stale = _enrich_deal(stale_deal, contact, now)
    assert enriched_stale["contact_name"] == "Rohan Patel"
    assert enriched_stale["contact_phone"] == "919876543210"
    assert enriched_stale["days_in_stage"] == 9
    assert enriched_stale["is_stale"] is True

    won_deal = Deal(
        id=2,
        contact_id=10,
        title="Closed Deal",
        stage="won",
        probability=100,
        stage_entered_at=now - timedelta(days=20),
    )
    assert _enrich_deal(won_deal, contact, now)["is_stale"] is False

    overdue_task = CRMTask(
        id=5,
        contact_id=10,
        deal_id=1,
        title="Send revised quote",
        task_type="quote",
        due_at=now - timedelta(hours=3),
        priority="high",
        status="open",
    )
    enriched_task = _enrich_task(overdue_task, contact, stale_deal, now)
    assert enriched_task["contact_name"] == "Rohan Patel"
    assert enriched_task["deal_title"] == "PowerMill 5-axis"
    assert enriched_task["is_overdue"] is True

    done_task = CRMTask(
        id=6,
        title="Completed call",
        due_at=now - timedelta(days=2),
        status="done",
    )
    assert _enrich_task(done_task, None, None, now)["is_overdue"] is False


def test_deals_crud_and_rbac() -> None:
    sample_deal = {
        "id": 11,
        "contact_id": 4,
        "title": "Fusion CAM 5 seats",
        "company": "Precision Tooling Pvt Ltd",
        "product_line": "Autodesk CAM",
        "seat_count": 5,
        "value_inr": 625000.0,
        "stage": "qualified",
        "probability": 35,
        "owner_name": "Sagar",
        "days_in_stage": 0,
        "is_stale": False,
    }
    list_payload = {
        "items": [sample_deal],
        "summary": {
            "total_value_inr": 625000.0,
            "weighted_value_inr": 218750.0,
            "won_value_inr": 0.0,
            "open_count": 1,
            "by_stage": {
                "new": {"count": 0, "value_inr": 0.0},
                "qualified": {"count": 1, "value_inr": 625000.0},
                "demo_scheduled": {"count": 0, "value_inr": 0.0},
                "proposal": {"count": 0, "value_inr": 0.0},
                "won": {"count": 0, "value_inr": 0.0},
                "lost": {"count": 0, "value_inr": 0.0},
            },
        },
    }
    repo = _base_repo(
        list_deals=AsyncMock(return_value=list_payload),
        create_deal=AsyncMock(return_value=sample_deal),
        update_deal=AsyncMock(return_value={**sample_deal, "stage": "proposal", "probability": 75}),
        delete_deal=AsyncMock(return_value=True),
    )
    client, admin_headers, viewer_headers = _make_client(repo)

    # Unauthenticated -> 401
    assert client.get("/api/deals").status_code == 401
    assert client.post("/api/deals", json={"title": "Test Deal"}).status_code == 401
    assert client.patch("/api/deals/11", json={"stage": "proposal"}).status_code == 401
    assert client.delete("/api/deals/11").status_code == 401

    # Viewer can read but cannot mutate
    listed = client.get(
        "/api/deals",
        params={"q": "Fusion", "stage": "qualified", "owner": "Sagar", "product_line": "Autodesk CAM"},
        headers=viewer_headers,
    )
    assert listed.status_code == 200
    assert listed.json()["summary"]["open_count"] == 1
    repo.list_deals.assert_awaited_once_with(
        q="Fusion", stage="qualified", owner="Sagar", product_line="Autodesk CAM"
    )
    assert (
        client.post("/api/deals", json={"title": "Blocked"}, headers=viewer_headers).status_code
        == 403
    )
    assert (
        client.patch("/api/deals/11", json={"stage": "won"}, headers=viewer_headers).status_code
        == 403
    )
    assert client.delete("/api/deals/11", headers=viewer_headers).status_code == 403

    # Admin CRUD
    created = client.post(
        "/api/deals",
        json={
            "contact_id": 4,
            "title": "Fusion CAM 5 seats",
            "product_line": "Autodesk CAM",
            "seat_count": 5,
            "value_inr": 625000,
            "stage": "qualified",
            "owner_name": "Sagar",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201
    assert created.json()["id"] == 11

    updated = client.patch(
        "/api/deals/11",
        json={"stage": "proposal"},
        headers=admin_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["stage"] == "proposal"
    repo.update_deal.assert_awaited_once_with(11, {"stage": "proposal"})

    deleted = client.delete("/api/deals/11", headers=admin_headers)
    assert deleted.status_code == 204
    repo.delete_deal.assert_awaited_once_with(11)

    # Validation errors -> 422
    assert (
        client.post("/api/deals", json={"title": "  ", "stage": "new"}, headers=admin_headers).status_code
        == 422
    )
    assert (
        client.post(
            "/api/deals", json={"title": "Valid", "stage": "invalid_stage"}, headers=admin_headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/deals", json={"title": "Valid", "value_inr": -100}, headers=admin_headers
        ).status_code
        == 422
    )
    assert (
        client.patch("/api/deals/11", json={"stage": None}, headers=admin_headers).status_code
        == 422
    )

    # Missing deal -> 404
    repo.update_deal = AsyncMock(return_value=None)
    repo.delete_deal = AsyncMock(return_value=False)
    assert (
        client.patch("/api/deals/999", json={"stage": "won"}, headers=admin_headers).status_code
        == 404
    )
    assert client.delete("/api/deals/999", headers=admin_headers).status_code == 404


def test_tasks_crud_and_rbac() -> None:
    sample_task = {
        "id": 21,
        "contact_id": 4,
        "deal_id": 11,
        "title": "Schedule 5-axis demo",
        "task_type": "demo",
        "priority": "high",
        "status": "open",
        "assigned_to": "Sagar",
        "is_overdue": False,
    }
    repo = _base_repo(
        list_tasks=AsyncMock(return_value=[sample_task]),
        create_task=AsyncMock(return_value=sample_task),
        update_task=AsyncMock(return_value={**sample_task, "status": "done"}),
        delete_task=AsyncMock(return_value=True),
    )
    client, admin_headers, viewer_headers = _make_client(repo)

    # Unauthenticated -> 401
    assert client.get("/api/tasks").status_code == 401
    assert client.post("/api/tasks", json={"title": "Call lead"}).status_code == 401
    assert client.patch("/api/tasks/21", json={"status": "done"}).status_code == 401
    assert client.delete("/api/tasks/21").status_code == 401

    # Viewer can read, cannot mutate
    listed = client.get(
        "/api/tasks",
        params={"status": "open", "contact_id": 4, "deal_id": 11, "limit": 25},
        headers=viewer_headers,
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    repo.list_tasks.assert_awaited_once_with(status="open", contact_id=4, deal_id=11, limit=25)
    assert (
        client.post("/api/tasks", json={"title": "Blocked task"}, headers=viewer_headers).status_code
        == 403
    )
    assert (
        client.patch("/api/tasks/21", json={"status": "done"}, headers=viewer_headers).status_code
        == 403
    )
    assert client.delete("/api/tasks/21", headers=viewer_headers).status_code == 403

    # Admin CRUD
    created = client.post(
        "/api/tasks",
        json={
            "contact_id": 4,
            "deal_id": 11,
            "title": "Schedule 5-axis demo",
            "task_type": "demo",
            "priority": "high",
            "assigned_to": "Sagar",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201
    assert created.json()["id"] == 21

    updated = client.patch("/api/tasks/21", json={"status": "done"}, headers=admin_headers)
    assert updated.status_code == 200
    assert updated.json()["status"] == "done"
    repo.update_task.assert_awaited_once_with(21, {"status": "done"})

    deleted = client.delete("/api/tasks/21", headers=admin_headers)
    assert deleted.status_code == 204
    repo.delete_task.assert_awaited_once_with(21)

    # Validation errors -> 422
    assert (
        client.post(
            "/api/tasks", json={"title": "Call", "task_type": "invalid"}, headers=admin_headers
        ).status_code
        == 422
    )
    assert (
        client.patch("/api/tasks/21", json={"status": None}, headers=admin_headers).status_code
        == 422
    )

    # Missing task -> 404
    repo.update_task = AsyncMock(return_value=None)
    repo.delete_task = AsyncMock(return_value=False)
    assert (
        client.patch("/api/tasks/999", json={"status": "done"}, headers=admin_headers).status_code
        == 404
    )
    assert client.delete("/api/tasks/999", headers=admin_headers).status_code == 404


def test_global_search_endpoint() -> None:
    search_result = {
        "contacts": [{"id": 1, "name": "Apex CNC", "phone": "919876543210"}],
        "deals": [{"id": 11, "title": "Apex PowerMill", "stage": "proposal"}],
        "meetings": [{"id": 3, "name": "Apex Demo", "status": "confirmed"}],
    }
    repo = _base_repo(global_search=AsyncMock(return_value=search_result))
    client, _, viewer_headers = _make_client(repo)

    assert client.get("/api/search", params={"q": "Apex"}).status_code == 401

    resp = client.get("/api/search", params={"q": "Apex", "limit": 8}, headers=viewer_headers)
    assert resp.status_code == 200
    assert resp.json() == search_result
    repo.global_search.assert_awaited_once_with(q="Apex", limit=8)

    # Query length & limit validation
    assert client.get("/api/search", params={"q": "x" * 121}, headers=viewer_headers).status_code == 422
    assert client.get("/api/search", params={"q": "ok", "limit": 50}, headers=viewer_headers).status_code == 422


def test_contact_input_notes_and_assigned_to() -> None:
    saved = {
        "id": 4,
        "name": "Rohan Patel",
        "phone": "919876543210",
        "assigned_to": "Sagar",
        "notes": "Interested in 5-axis milling seats",
    }
    repo = _base_repo(save_contact=AsyncMock(return_value=saved))
    client, admin_headers, viewer_headers = _make_client(repo)

    # RBAC check
    assert (
        client.post(
            "/api/crm/contacts",
            json={"name": "Rohan Patel", "phone": "9876543210"},
            headers=viewer_headers,
        ).status_code
        == 403
    )

    # Create persists notes and assigned_to
    created = client.post(
        "/api/crm/contacts",
        json={
            "name": "Rohan Patel",
            "phone": "9876543210",
            "assigned_to": "Sagar",
            "notes": "Interested in 5-axis milling seats",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201
    create_arg = repo.save_contact.await_args_list[0].args[0]
    assert create_arg["assigned_to"] == "Sagar"
    assert create_arg["notes"] == "Interested in 5-axis milling seats"

    # Update with notes/assigned_to sends them; omitting them does not overwrite existing values
    updated = client.put(
        "/api/crm/contacts/4",
        json={
            "name": "Rohan Patel",
            "phone": "919876543210",
            "assigned_to": "Neha",
            "notes": "Updated note",
        },
        headers=admin_headers,
    )
    assert updated.status_code == 200
    update_arg = repo.save_contact.await_args_list[1].args[0]
    assert update_arg["assigned_to"] == "Neha"
    assert update_arg["notes"] == "Updated note"

    omitted = client.put(
        "/api/crm/contacts/4",
        json={"name": "Rohan Patel", "phone": "919876543210"},
        headers=admin_headers,
    )
    assert omitted.status_code == 200
    omitted_arg = repo.save_contact.await_args_list[2].args[0]
    assert "assigned_to" not in omitted_arg
    assert "notes" not in omitted_arg


def test_public_meeting_create_passes_company_and_city() -> None:
    repo = _base_repo(
        create_meeting=AsyncMock(return_value={"id": 42, "status": "requested"})
    )
    client, _, _ = _make_client(repo)

    booking_day = datetime.now(IST).date() + timedelta(days=5)
    while booking_day.weekday() == 6:
        booking_day += timedelta(days=1)

    resp = client.post(
        "/api/public/meetings",
        json={
            "name": "Kiran Mehta",
            "phone": "9876543211",
            "email": "kiran@precisioncnc.in",
            "company": "Precision CNC Works",
            "city": "Vadodara",
            "meeting_date": booking_day.isoformat(),
            "start_time": "10:00",
            "interest": "Autodesk PowerMill",
            "purpose": "Need 5-axis post processor demo",
        },
    )
    assert resp.status_code == 201
    assert resp.json()["meeting_id"] == 42
    created_payload = repo.create_meeting.await_args.args[0]
    assert created_payload["company"] == "Precision CNC Works"
    assert created_payload["city"] == "Vadodara"


def test_analytics_and_conversation_context_enrichment() -> None:
    pipeline_data = {
        "open_deals_count": 3,
        "open_value_inr": 900000.0,
        "weighted_forecast_inr": 450000.0,
        "won_value_inr": 250000.0,
        "open_tasks_count": 4,
        "overdue_tasks_count": 1,
        "by_stage": [{"stage": "new", "count": 1, "value_inr": 300000.0}],
        "upcoming_tasks": [],
    }
    bundle_data = {
        "deals": [{"id": 11, "title": "Fusion CAM"}],
        "tasks": [{"id": 21, "title": "Follow up"}],
        "meetings": [{"id": 42, "status": "confirmed"}],
        "conversation_id": 7,
    }
    repo = _base_repo(
        analytics=AsyncMock(return_value={"total_meetings": 10}),
        pipeline_analytics=AsyncMock(return_value=pipeline_data),
        get_conversation=AsyncMock(
            return_value={"id": 7, "contact_id": 4, "phone": "919876543210", "is_taken_over": False}
        ),
        list_messages=AsyncMock(return_value=[]),
        within_service_window=AsyncMock(return_value=True),
        contact_context_bundle=AsyncMock(return_value=bundle_data),
    )
    client, _, viewer_headers = _make_client(repo)

    analytics_resp = client.get("/api/dashboard/analytics", headers=viewer_headers)
    assert analytics_resp.status_code == 200
    assert analytics_resp.json()["pipeline"] == pipeline_data

    conv_resp = client.get("/api/conversations/7", headers=viewer_headers)
    assert conv_resp.status_code == 200
    body = conv_resp.json()
    assert body["deals"] == bundle_data["deals"]
    assert body["tasks"] == bundle_data["tasks"]
    assert body["meetings"] == bundle_data["meetings"]
    repo.contact_context_bundle.assert_awaited_once_with(4)
