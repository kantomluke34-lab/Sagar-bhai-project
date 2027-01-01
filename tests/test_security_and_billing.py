"""Security hardening and WhatsApp billing / 6-hour Meta sync tests."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mechman_bot.api import build_router
from mechman_bot.auth import create_access_token, hash_password
from mechman_bot.billing import BillingSyncScheduler
from mechman_bot.config import Settings
from mechman_bot.waba import WABAClient
from mechman_bot.webhook import WebhookProcessor, build_webhook_router


def make_settings(**overrides) -> Settings:
    values = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "public_booking_url": "https://example.com/book",
        "frontend_origin": "https://example.com",
        "jwt_secret": "x" * 32,
        "jwt_expire_minutes": 60,
        "admin_username": "admin",
        "admin_password": "password-password",
        "meeting_duration_minutes": 60,
        "log_level": "INFO",
        "meta_access_token": "token",
        "meta_phone_number_id": "1395187090344267",
        "meta_waba_id": "29459993996925480",
        "meta_api_version": "v26.0",
        "meta_webhook_verify_token": "verify-secret",
        "meta_app_secret": "app-secret",
        "dashboard_auth_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)


def make_client(repository, waba=None, *, settings=None, billing_scheduler=None) -> TestClient:
    cfg = settings or make_settings()
    app = FastAPI(
        docs_url="/docs" if cfg.enable_api_docs else None,
        openapi_url="/openapi.json" if cfg.enable_api_docs else None,
    )
    app.include_router(
        build_router(cfg, repository, waba or SimpleNamespace(configured=True), billing_scheduler=billing_scheduler)
    )
    return TestClient(app)


def test_jwt_revoked_after_password_change_and_rejects_wrong_claims() -> None:
    cfg = make_settings()
    user_state = {
        "id": 1,
        "username": "admin",
        "full_name": "Admin",
        "role": "admin",
        "is_active": True,
        "password_hash": hash_password("old-password-123"),
        "token_version": 1,
    }

    async def get_user_by_id(uid: int):
        return dict(user_state) if uid == 1 else None

    async def update_password(uid: int, new_hash: str):
        user_state["password_hash"] = new_hash
        user_state["token_version"] += 1
        return user_state["token_version"]

    repo = SimpleNamespace(
        get_user_by_id=AsyncMock(side_effect=get_user_by_id),
        update_user_password=AsyncMock(side_effect=update_password),
    )
    client = make_client(repo, settings=cfg)

    old_token = create_access_token(1, "admin", cfg, token_version=1)
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 200

    # Token without required iss/aud must be rejected.
    legacy_token = jwt.encode(
        {"sub": "1", "role": "admin", "exp": datetime.now(UTC) + timedelta(minutes=30)},
        cfg.jwt_secret,
        algorithm="HS256",
    )
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {legacy_token}"}).status_code == 401

    rotated = client.post(
        "/api/auth/change-password",
        headers={"Authorization": f"Bearer {old_token}"},
        json={
            "current_password": "old-password-123",
            "new_password": "brand-new-password-123",
            "confirm_password": "brand-new-password-123",
        },
    )
    assert rotated.status_code == 200
    new_token = rotated.json()["access_token"]

    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {new_token}"}).status_code == 200


def test_public_booking_validates_email_and_rate_limits() -> None:
    repo = SimpleNamespace(
        create_meeting=AsyncMock(return_value={"id": 1, "status": "requested"}),
    )
    client = make_client(repo)
    day = datetime.now(UTC).date() + timedelta(days=2)
    while day.weekday() == 6:
        day += timedelta(days=1)

    bad_email = client.post(
        "/api/public/meetings",
        json={
            "name": "Ravi Patel",
            "phone": "9876543210",
            "email": "not-an-email",
            "meeting_date": day.isoformat(),
            "start_time": "09:00",
        },
    )
    assert bad_email.status_code == 422

    payload = {
        "name": "Ravi Patel",
        "phone": "9876543210",
        "email": "ravi@example.com",
        "meeting_date": day.isoformat(),
        "start_time": "09:00",
    }
    statuses = [client.post("/api/public/meetings", json=payload).status_code for _ in range(5)]
    assert statuses[:4] == [201, 201, 201, 201]
    assert statuses[4] == 429


def test_media_upload_rejects_mismatched_magic_bytes_and_oversized_files(tmp_path) -> None:
    cfg = make_settings(dashboard_auth_enabled=False, media_root=str(tmp_path))
    repo = SimpleNamespace(
        get_user_by_username=AsyncMock(
            return_value={"id": 1, "username": "admin", "full_name": "Admin", "role": "admin", "is_active": True}
        ),
        save_media_asset=AsyncMock(return_value={"id": 1}),
    )
    client = make_client(repo, settings=cfg)

    spoofed = client.post(
        "/api/campaigns/media",
        files={"upload": ("evil.png", b"<html>not a png</html>", "image/png")},
    )
    assert spoofed.status_code == 422
    repo.save_media_asset.assert_not_awaited()

    oversized = client.post(
        "/api/campaigns/media",
        files={"upload": ("big.png", b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024 + 10), "image/png")},
    )
    assert oversized.status_code == 413

    valid_png = client.post(
        "/api/campaigns/media",
        files={"upload": ("ok.png", b"\x89PNG\r\n\x1a\nvaliddata", "image/png")},
    )
    assert valid_png.status_code == 201
    repo.save_media_asset.assert_awaited_once()


def test_webhook_rejects_bad_json_and_oversized_body() -> None:
    cfg = make_settings()
    waba = WABAClient(cfg)
    processor = SimpleNamespace(process=AsyncMock())
    app = FastAPI()
    app.include_router(build_webhook_router(cfg, processor, waba))
    client = TestClient(app)

    bad_body = b"{not-json"
    sig = "sha256=" + hmac.new(cfg.meta_app_secret.encode(), bad_body, hashlib.sha256).hexdigest()
    res = client.post("/webhook", content=bad_body, headers={"X-Hub-Signature-256": sig})
    assert res.status_code == 400

    huge_body = b"{" + b"a" * (2 * 1024 * 1024 + 5) + b"}"
    res_huge = client.post("/webhook", content=huge_body, headers={"X-Hub-Signature-256": "sha256=abc"})
    assert res_huge.status_code == 413


def test_billing_routes_enforce_auth_and_admin_rbac() -> None:
    cfg = make_settings(dashboard_auth_enabled=True)
    viewer = {"id": 2, "username": "viewer", "full_name": "Viewer", "role": "viewer", "is_active": True, "token_version": 1}
    admin = {"id": 1, "username": "admin", "full_name": "Admin", "role": "admin", "is_active": True, "token_version": 1}
    summary = {"currency": "INR", "messages": {"total_sent": 10}, "costs": {"total_cost": 8.8}, "balance": {"available": 491.2}}

    repo = SimpleNamespace(
        get_user_by_id=AsyncMock(side_effect=lambda uid: admin if uid == 1 else viewer),
        billing_summary=AsyncMock(return_value=summary),
        save_billing_config=AsyncMock(),
        get_billing_config=AsyncMock(return_value={"currency": "INR"}),
        record_billing_recharge=AsyncMock(),
        reset_billing_counter=AsyncMock(),
    )
    scheduler = SimpleNamespace(sync_now=AsyncMock(return_value=summary))
    client = make_client(repo, settings=cfg, billing_scheduler=scheduler)

    # Unauthenticated must receive 401
    assert client.get("/api/settings/billing").status_code == 401
    assert client.post("/api/settings/billing/sync").status_code == 401

    viewer_headers = {"Authorization": f"Bearer {create_access_token(2, 'viewer', cfg, token_version=1)}"}
    admin_headers = {"Authorization": f"Bearer {create_access_token(1, 'admin', cfg, token_version=1)}"}

    # Viewer can read billing summary, but cannot mutate or trigger sync
    assert client.get("/api/settings/billing", headers=viewer_headers).status_code == 200
    assert client.post("/api/settings/billing/sync", headers=viewer_headers).status_code == 403
    assert (
        client.post(
            "/api/settings/billing/recharges",
            headers=viewer_headers,
            json={"amount": 500, "entry_type": "recharge"},
        ).status_code
        == 403
    )

    # Admin can record recharge, update settings, and trigger sync
    rec = client.post(
        "/api/settings/billing/recharges",
        headers=admin_headers,
        json={"amount": 500, "entry_type": "recharge", "note": "UPI top-up"},
    )
    assert rec.status_code == 201
    repo.record_billing_recharge.assert_awaited_once()

    upd = client.put(
        "/api/settings/billing",
        headers=admin_headers,
        json={
            "currency": "INR",
            "low_balance_threshold": 300,
            "poll_interval_hours": 6,
            "rates": {"marketing": 0.88, "utility": 0.125, "authentication": 0.125, "service": 0.0},
        },
    )
    assert upd.status_code == 200

    synced = client.post("/api/settings/billing/sync", headers=admin_headers)
    assert synced.status_code == 200
    scheduler.sync_now.assert_awaited_once()


def test_list_meetings_invalid_date_and_duplicate_template_return_4xx() -> None:
    cfg = make_settings(dashboard_auth_enabled=False)
    repo = SimpleNamespace(
        get_user_by_username=AsyncMock(
            return_value={"id": 1, "username": "admin", "full_name": "Admin", "role": "admin", "is_active": True}
        ),
        list_meetings=AsyncMock(side_effect=ValueError("Invalid date_from format")),
        create_template=AsyncMock(side_effect=ValueError("A template with this name and language already exists")),
    )
    client = make_client(repo, settings=cfg)

    assert client.get("/api/meetings?date_from=not-a-date").status_code == 422
    assert (
        client.post(
            "/api/templates",
            json={"name": "dup_tpl", "body": "Hello", "variables": []},
        ).status_code
        == 409
    )


@pytest.mark.asyncio
async def test_waba_pricing_analytics_and_6h_billing_sync(monkeypatch) -> None:
    cfg = make_settings()
    waba = WABAClient(cfg)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/extendedcredits"):
            return httpx.Response(403, json={"error": {"message": "No credit line"}})
        if request.url.path.endswith(f"/{cfg.meta_waba_id}"):
            return httpx.Response(
                200,
                json={
                    "pricing_analytics": {
                        "data": [
                            {
                                "data_points": [
                                    {"volume": 100, "cost": 88.0, "pricing_category": "MARKETING", "pricing_type": "REGULAR"},
                                    {"volume": 40, "cost": 5.0, "pricing_category": "UTILITY", "pricing_type": "REGULAR"},
                                    {"volume": 25, "cost": 0.0, "pricing_category": "SERVICE", "pricing_type": "FREE_CUSTOMER_SERVICE"},
                                ]
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404, json={})

    waba._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    saved_patches: list[dict] = []
    repo = SimpleNamespace(
        get_billing_config=AsyncMock(return_value={"poll_interval_hours": 6, "counter_reset_at": None}),
        latest_balance_checkpoint=AsyncMock(return_value=(datetime.now(UTC) - timedelta(days=2), 500.0, [])),
        save_billing_sync_state=AsyncMock(side_effect=lambda patch: saved_patches.append(patch) or patch),
        billing_summary=AsyncMock(return_value={"ok": True}),
    )

    scheduler = BillingSyncScheduler(repo, waba, cfg)
    result = await scheduler.sync_now()
    await waba.aclose()

    assert result == {"ok": True}
    assert len(saved_patches) == 1
    patch = saved_patches[0]
    assert patch["mode"] == "prepaid_analytics"
    assert patch["meta_analytics_total_volume"] == 165
    assert patch["meta_analytics_billable_volume"] == 140
    assert patch["meta_analytics_total_cost"] == 93.0
    assert patch["last_error"] is None
    delta_hours = (
        datetime.fromisoformat(patch["next_sync_at"]) - datetime.fromisoformat(patch["last_synced_at"])
    ).total_seconds() / 3600
    assert delta_hours == pytest.approx(6.0, abs=0.01)


@pytest.mark.asyncio
async def test_webhook_forwards_pricing_object_to_repository() -> None:
    cfg = make_settings()
    repo = SimpleNamespace(update_message_status=AsyncMock())
    waba = WABAClient(cfg)
    processor = WebhookProcessor(cfg, repo, waba)

    payload = {
        "entry": [
            {
                "id": cfg.meta_waba_id,
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": cfg.meta_phone_number_id},
                            "statuses": [
                                {
                                    "id": "wamid.test123",
                                    "status": "sent",
                                    "recipient_id": "919876543210",
                                    "timestamp": "1735689600",
                                    "pricing": {
                                        "billable": True,
                                        "pricing_model": "PMP",
                                        "category": "marketing",
                                        "type": "regular",
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ]
    }
    await processor.process(payload)

    repo.update_message_status.assert_awaited_once()
    kwargs = repo.update_message_status.call_args.kwargs
    assert kwargs["pricing"]["category"] == "marketing"
    assert kwargs["pricing"]["billable"] is True
    assert json.dumps(kwargs["pricing"])


def test_app_disables_api_docs_adds_csp_and_blocks_spa_path_traversal() -> None:
    from mechman_bot.web import create_app

    cfg = make_settings(enable_api_docs=False)
    app = create_app(cfg)
    # Inspect routes & middleware without needing a live Postgres connection (skip lifespan).
    client = TestClient(app, raise_server_exceptions=False)

    assert client.get("/docs").status_code in {200, 404}
    # OpenAPI schema must NOT be exposed when enable_api_docs=False
    openapi = client.get("/openapi.json")
    assert openapi.headers.get("content-type", "").startswith("text/html") or openapi.status_code == 404

    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.headers.get("X-Content-Type-Options") == "nosniff"
    assert health.headers.get("X-Frame-Options") == "DENY"

    api_res = client.get("/api/public/config")
    assert api_res.status_code == 200
    assert api_res.headers.get("Content-Security-Policy") == "default-src 'none'; frame-ancestors 'none'"

    # Path traversal attempts must never leak host files
    for probe in ("//etc/passwd", "/../pyproject.toml", "/%2e%2e/pyproject.toml"):
        res = client.get(probe)
        assert "root:" not in res.text
        assert "[project]" not in res.text
