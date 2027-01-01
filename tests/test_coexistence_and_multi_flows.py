"""Tests for Tech Provider Coexistence, Auto-Reply Shield, and Multi-Trigger DM Flows."""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mechman_bot.api import build_router
from mechman_bot.auth import create_access_token
from mechman_bot.auto_reply_guard import DEFAULT_AUTOMATION_SETTINGS, detect_automated_reply
from mechman_bot.coexistence_repository import sanitize_waba_connection
from mechman_bot.config import Settings
from mechman_bot.crypto import decrypt_token, encrypt_token
from mechman_bot.dm_flow_engine import DMFlowEngine
from mechman_bot.dm_flows import (
    DMFlowCreate,
    matches_keyword_trigger,
    simulate_flow,
    validate_flow_graph,
)
from mechman_bot.rate_limits import (
    DEFAULT_RATE_LIMIT_SETTINGS,
    META_COEXISTENCE_SAFE_MPM,
    effective_max_messages_per_minute,
    effective_sender_gap,
)
from mechman_bot.waba import WABAClient
from mechman_bot.webhook import WebhookProcessor


def _settings(**overrides: Any) -> Settings:
    base = dict(
        database_url="postgresql+asyncpg://u:p@localhost:5432/mechman",
        public_booking_url="https://mechman-crm.vercel.app/book",
        frontend_origin="https://mechman-crm.vercel.app",
        jwt_secret="s" * 48,
        jwt_expire_minutes=720,
        admin_username="admin",
        admin_password="super-secret-password",
        meeting_duration_minutes=60,
        log_level="INFO",
        meta_access_token="env-token",
        meta_phone_number_id="1395187090344267",
        meta_waba_id="29459993996925480",
        meta_api_version="v26.0",
        meta_webhook_verify_token="verify-tok",
        meta_app_secret="col-app-secret-123",
        meta_app_id="1718816729780994",
        meta_tech_provider_app_id="1718816729780994",
        meta_embedded_signup_config_id="2601914820286584",
        token_encryption_key="k" * 40,
        col_hub_webhook_secret="hub-secret-456",
        legacy_cam_bot_enabled=False,
        coexistence_auto_takeover=True,
    )
    base.update(overrides)
    return Settings(**base)


def test_token_encryption_roundtrip_and_sanitization() -> None:
    secret = "my-strong-encryption-passphrase-32chars"
    ciphertext = encrypt_token("EAAG-secret-client-token", secret)
    assert "EAAG-secret-client-token" not in ciphertext
    assert decrypt_token(ciphertext, secret) == "EAAG-secret-client-token"

    with pytest.raises(ValueError):
        decrypt_token(ciphertext, "wrong-secret-passphrase-32chars!!")

    sanitized = sanitize_waba_connection(
        {
            "id": 1,
            "waba_id": "29459993996925480",
            "phone_number_id": "1395187090344267",
            "connection_mode": "coexistence",
            "status": "connected",
            "access_token_encrypted": ciphertext,
            "access_token": "EAAG-secret-client-token",
            "onboarded_at": datetime.now(UTC) - timedelta(hours=2),
            "last_echo_at": datetime.now(UTC) - timedelta(days=11),
        }
    )
    assert "access_token_encrypted" not in sanitized
    assert "access_token" not in sanitized
    assert sanitized["sync_window_open"] is True
    assert sanitized["keepalive_days_idle"] >= 11
    assert sanitized["keepalive_warning"] is True


def test_dual_webhook_signature_validation() -> None:
    settings = _settings()
    client = WABAClient(settings)
    body = b'{"entry":[]}'
    meta_sig = "sha256=" + hmac.new(b"col-app-secret-123", body, hashlib.sha256).hexdigest()
    hub_sig = "sha256=" + hmac.new(b"hub-secret-456", body, hashlib.sha256).hexdigest()

    assert client.validate_signature(body, meta_sig) is True
    assert client.validate_signature(body, None, col_signature=hub_sig) is True
    assert client.validate_signature(body, "sha256=deadbeef", col_signature="sha256=bad") is False


def test_coexistence_20_mps_ceiling_enforced() -> None:
    aggressive = {
        **DEFAULT_RATE_LIMIT_SETTINGS,
        "sender_gap_seconds": 0.01,
        "max_messages_per_minute": 4000,
    }
    assert effective_max_messages_per_minute(aggressive, connection_mode="coexistence") == META_COEXISTENCE_SAFE_MPM
    assert effective_sender_gap(aggressive, connection_mode="coexistence") >= 0.06
    assert effective_max_messages_per_minute(aggressive, connection_mode="cloud_api_only") == 4000


def test_auto_reply_shield_detects_b2b_and_instant_but_allows_buttons() -> None:
    cfg = {**DEFAULT_AUTOMATION_SETTINGS, "custom_auto_reply_phrases": ["welcome to xyz motors"]}

    flagged, reason = detect_automated_reply(
        "Thank you for contacting Apex Engineering! We are currently unavailable.",
        message_type="text",
        seconds_since_last_outbound=120.0,
        settings_cfg=cfg,
    )
    assert flagged is True
    assert reason and reason.startswith("matched_phrase:")

    flagged_custom, _ = detect_automated_reply(
        "Welcome to XYZ Motors, press 1 for sales",
        message_type="text",
        seconds_since_last_outbound=60.0,
        settings_cfg=cfg,
    )
    assert flagged_custom is True

    flagged_fast, fast_reason = detect_automated_reply(
        "Hi there, we received your message and will reply soon.",
        message_type="text",
        seconds_since_last_outbound=1.5,
        settings_cfg=cfg,
    )
    assert flagged_fast is True
    assert fast_reason is not None

    # Deliberate button clicks are NEVER blocked even 1 second after campaign send
    flagged_btn, _ = detect_automated_reply(
        "Book a demo",
        message_type="button",
        seconds_since_last_outbound=1.0,
        settings_cfg=cfg,
    )
    assert flagged_btn is False


def test_multi_trigger_dm_flow_validation_and_simulator() -> None:
    keyword_graph = {
        "nodes": [
            {"id": "start", "type": "start", "position": {"x": 0, "y": 0}, "config": {}},
            {
                "id": "greet",
                "type": "send_text",
                "position": {"x": 0, "y": 120},
                "config": {"text": "Hi {{name}}, here is our CNC machine brochure!"},
            },
            {"id": "done", "type": "end", "position": {"x": 0, "y": 240}, "config": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "greet", "source_handle": "default"},
            {"id": "e2", "source": "greet", "target": "done", "source_handle": "default"},
        ],
    }

    # Campaign trigger still requires reply_router / wait_reply right after start
    with pytest.raises(ValueError):
        validate_flow_graph(keyword_graph, trigger_type="campaign")

    # Keyword trigger allows start -> send_text directly
    model = DMFlowCreate(
        name="Brochure Keyword Flow",
        trigger_type="keyword",
        trigger_config={"keywords": ["brochure", "price"], "match_mode": "contains"},
        priority=10,
        graph=keyword_graph,
    )
    assert model.trigger_type == "keyword"
    assert matches_keyword_trigger("Can you send price list?", model.trigger_config) == "price"
    assert matches_keyword_trigger("Hello!", model.trigger_config) is None

    sim = simulate_flow(keyword_graph, trigger_type="keyword")
    assert sim["status"] == "completed"
    assert any("brochure" in str(step.get("message", "")).lower() for step in sim["steps"])


@pytest.mark.asyncio
async def test_webhook_coexistence_echo_history_sync_and_account_update() -> None:
    settings = _settings()
    repo = AsyncMock()
    repo.get_automation_settings = AsyncMock(return_value=dict(DEFAULT_AUTOMATION_SETTINGS))
    repo.upsert_conversation = AsyncMock(return_value={"id": 42, "phone": "919876543210", "is_taken_over": False})
    repo.add_message = AsyncMock(return_value={"id": 100})
    repo.set_takeover = AsyncMock(return_value={"id": 42, "is_taken_over": True})
    repo.pause_active_dm_flows_for_conversation = AsyncMock(return_value=1)
    repo.update_waba_connection_sync = AsyncMock(return_value=None)
    repo.sync_smb_app_contact = AsyncMock(return_value={"id": 9})
    repo.record_history_message = AsyncMock(return_value=True)
    repo.handle_account_update_event = AsyncMock(return_value={"status": "disconnected"})
    repo.record_outbound_billing_event = AsyncMock()

    waba = AsyncMock()
    waba.active_connection_info = AsyncMock(
        return_value={
            "waba_id": "29459993996925480",
            "phone_number_id": "1395187090344267",
            "connection_mode": "coexistence",
        }
    )
    waba.invalidate_connection_cache = lambda: None

    processor = WebhookProcessor(settings, repo, waba)

    # 1. smb_message_echoes -> mobile_app outbound, auto-takeover, pause DM flows, ZERO paid billing
    await processor.process(
        {
            "entry": [
                {
                    "id": "29459993996925480",
                    "changes": [
                        {
                            "field": "smb_message_echoes",
                            "value": {
                                "metadata": {"phone_number_id": "1395187090344267"},
                                "message_echoes": [
                                    {
                                        "id": "wamid.echo1",
                                        "from": "919023785409",
                                        "to": "919876543210",
                                        "timestamp": "1735689600",
                                        "type": "text",
                                        "text": {"body": "Hi, calling you in 5 mins"},
                                    }
                                ],
                            },
                        }
                    ],
                }
            ]
        }
    )
    repo.add_message.assert_awaited()
    assert repo.add_message.call_args.kwargs["sender"] == "mobile_app"
    assert repo.add_message.call_args.kwargs["queue_bot_reply"] is False
    repo.set_takeover.assert_awaited_with(42, True)
    repo.pause_active_dm_flows_for_conversation.assert_awaited_with(
        42, "919876543210", reason="mobile_app_echo"
    )
    repo.record_outbound_billing_event.assert_not_awaited()

    # Duplicate echo redelivery (add_message returns None) must NOT re-trigger takeover
    repo.add_message = AsyncMock(return_value=None)
    repo.set_takeover.reset_mock()
    await processor.process(
        {
            "entry": [
                {
                    "id": "29459993996925480",
                    "changes": [
                        {
                            "field": "smb_message_echoes",
                            "value": {
                                "metadata": {"phone_number_id": "1395187090344267"},
                                "message_echoes": [
                                    {
                                        "id": "wamid.echo1",
                                        "from": "919023785409",
                                        "to": "919876543210",
                                        "timestamp": "1735689600",
                                        "type": "text",
                                        "text": {"body": "Hi, calling you in 5 mins"},
                                    }
                                ],
                            },
                        }
                    ],
                }
            ]
        }
    )
    repo.set_takeover.assert_not_awaited()

    # 2. smb_app_state_sync
    await processor.process(
        {
            "entry": [
                {
                    "id": "29459993996925480",
                    "changes": [
                        {
                            "field": "smb_app_state_sync",
                            "value": {
                                "state_sync": [
                                    {
                                        "type": "contact",
                                        "action": "add",
                                        "contact": {
                                            "phone_number": "+91 98765 43210",
                                            "full_name": "Rohan Patel",
                                        },
                                    }
                                ]
                            },
                        }
                    ],
                }
            ]
        }
    )
    repo.sync_smb_app_contact.assert_awaited()

    # 3. history backfill (zero bot reply, zero billing)
    await processor.process(
        {
            "entry": [
                {
                    "id": "29459993996925480",
                    "changes": [
                        {
                            "field": "history",
                            "value": {
                                "history": [
                                    {
                                        "metadata": {"phase": 2, "chunk_order": 1, "progress": 100},
                                        "threads": [
                                            {
                                                "id": "919876543210",
                                                "messages": [
                                                    {
                                                        "id": "wamid.hist1",
                                                        "from": "919876543210",
                                                        "timestamp": "1735600000",
                                                        "type": "text",
                                                        "text": {"body": "Old message"},
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                ]
                            },
                        }
                    ],
                }
            ]
        }
    )
    repo.record_history_message.assert_awaited()

    # 4. account_update
    await processor.process(
        {
            "entry": [
                {
                    "id": "29459993996925480",
                    "changes": [
                        {
                            "field": "account_update",
                            "value": {"event": "PARTNER_APP_UNINSTALLED"},
                        }
                    ],
                }
            ]
        }
    )
    repo.handle_account_update_event.assert_awaited_with(
        "29459993996925480", "PARTNER_APP_UNINSTALLED", {"event": "PARTNER_APP_UNINSTALLED"}
    )


@pytest.mark.asyncio
async def test_legacy_cam_bot_stays_silent_by_default_when_no_dm_flow_matches() -> None:
    settings = _settings(legacy_cam_bot_enabled=False)
    repo = AsyncMock()
    repo.get_conversation = AsyncMock(
        return_value={"id": 10, "phone": "919876543210", "is_taken_over": False, "bot_state": {}}
    )
    repo.get_automation_settings = AsyncMock(
        return_value={**DEFAULT_AUTOMATION_SETTINGS, "legacy_cam_bot_enabled": False}
    )
    repo.count_inbound_messages = AsyncMock(return_value=2)
    waba = AsyncMock()
    dm_engine = AsyncMock()
    dm_engine.handle_inbound = AsyncMock(return_value=False)

    processor = WebhookProcessor(settings, repo, waba, dm_flow_engine=dm_engine)
    await processor._reply(
        {
            "id": 1,
            "conversation_id": 10,
            "wa_message_id": "wamid.1",
            "body": "random hello",
            "metadata_json": {"type": "text", "text": {"body": "random hello"}},
            "occurred_at": datetime.now(UTC),
        }
    )
    waba.send_text.assert_not_awaited()


def test_embedded_signup_complete_api_orchestration() -> None:
    settings = _settings()
    token = create_access_token(1, "admin", settings, token_version=1)

    repo = AsyncMock()
    repo.get_user_by_id = AsyncMock(
        return_value={"id": 1, "username": "admin", "full_name": "Admin", "role": "admin", "is_active": True, "token_version": 1}
    )
    sanitized_conn = {
        "id": 1,
        "waba_id": "29459993996925480",
        "phone_number_id": "1395187090344267",
        "business_id": "225414978729415",
        "connection_mode": "coexistence",
        "status": "connected",
        "sync_window_open": True,
        "contacts_sync_status": "requested",
        "history_sync_status": "requested",
    }
    repo.upsert_waba_connection = AsyncMock(return_value=sanitized_conn)
    repo.update_waba_connection_sync = AsyncMock(return_value=sanitized_conn)
    repo.get_active_waba_connection = AsyncMock(return_value=sanitized_conn)

    waba = AsyncMock()
    waba.exchange_embedded_signup_code = AsyncMock(return_value="EAAG-live-business-token")
    waba.subscribe_waba_app = AsyncMock(return_value={"success": True})
    waba.trigger_coexistence_sync = AsyncMock(return_value={"request_id": "req_1"})
    waba.account_health = AsyncMock(
        return_value={"display_phone_number": "+91 90237 85409", "verified_name": "Mechman Solutions"}
    )
    waba.invalidate_connection_cache = lambda: None

    app = FastAPI()
    app.include_router(build_router(settings, repo, waba))
    client = TestClient(app)

    cfg_res = client.get(
        "/api/waba/embedded-signup/config", headers={"Authorization": f"Bearer {token}"}
    )
    assert cfg_res.status_code == 200
    assert cfg_res.json()["app_id"] == "1718816729780994"
    assert cfg_res.json()["config_id"] == "2601914820286584"

    res = client.post(
        "/api/waba/embedded-signup/complete",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "code": "AQB-oauth-code-1234",
            "waba_id": "29459993996925480",
            "phone_number_id": "1395187090344267",
            "business_id": "225414978729415",
            "finish_event": "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["subscribed"] is True
    assert data["contacts_sync"]["status"] == "requested"
    assert data["history_sync"]["status"] == "requested"
    assert "EAAG-live-business-token" not in res.text
    assert waba.trigger_coexistence_sync.await_count == 2


@pytest.mark.asyncio
async def test_dm_flow_engine_triggers_keyword_and_manual_flows() -> None:
    repo = AsyncMock()
    waba = AsyncMock()
    waba.send_text = AsyncMock(return_value="wamid.out1")

    kw_graph = {
        "nodes": [
            {"id": "start", "type": "start", "position": {"x": 0, "y": 0}, "config": {}},
            {"id": "reply", "type": "send_text", "position": {"x": 0, "y": 100}, "config": {"text": "Price list sent!"}},
            {"id": "end", "type": "end", "position": {"x": 0, "y": 200}, "config": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "reply", "source_handle": "default"},
            {"id": "e2", "source": "reply", "target": "end", "source_handle": "default"},
        ],
    }

    repo.claim_dm_flow_inbound = AsyncMock(return_value=None)
    repo.find_matching_inbound_flow = AsyncMock(
        return_value={
            "flow": {"id": 7, "trigger_type": "keyword"},
            "version": {"id": 11, "graph": kw_graph},
            "matched_keyword": "price",
        }
    )
    repo.create_triggered_dm_flow_execution = AsyncMock(return_value={"id": 55})
    repo.get_dm_flow_execution = AsyncMock(
        return_value={
            "id": 55,
            "phone": "919876543210",
            "conversation_id": 12,
            "current_node_id": "start",
            "variables": {"name": "Asha"},
            "graph": kw_graph,
            "status": "completed",
        }
    )
    repo.get_conversation = AsyncMock(
        return_value={"id": 12, "phone": "919876543210", "is_taken_over": False}
    )
    repo.within_service_window = AsyncMock(return_value=True)
    repo.add_message = AsyncMock(return_value={"id": 99})
    repo.record_outbound_billing_event = AsyncMock()
    repo.add_dm_flow_execution_event = AsyncMock()
    repo.set_dm_flow_execution_state = AsyncMock(return_value={"id": 55, "status": "completed"})

    engine = DMFlowEngine(repo, waba)
    handled = await engine.handle_inbound(
        phone="919876543210",
        conversation_id=12,
        message_id="wamid.in1",
        text="Please send price",
        payload=None,
        context_message_id=None,
        is_first_inbound=False,
    )
    assert handled is True
    waba.send_text.assert_awaited_with("919876543210", "Price list sent!")


@pytest.mark.asyncio
async def test_disconnected_db_connection_does_not_fallback_to_env_and_subsecond_autoreply() -> None:
    settings = _settings()
    waba = WABAClient(settings)
    waba.set_connection_provider(
        AsyncMock(
            return_value={
                "waba_id": "29459993996925480",
                "phone_number_id": "1395187090344267",
                "connection_mode": "coexistence",
                "status": "offboarded",
                "access_token": None,
            }
        )
    )
    info = await waba.active_connection_info()
    assert info["configured"] is False
    assert info["source"] == "database"

    # Sub-second integer-timestamp skew (-0.8s) must still trigger instant auto-reply guard
    flagged, reason = detect_automated_reply(
        "Hello! We received your inquiry and will reply soon.",
        message_type="text",
        seconds_since_last_outbound=-0.8,
        settings_cfg=DEFAULT_AUTOMATION_SETTINGS,
    )
    assert flagged is True
    assert reason == "instant_reply_0.0s"
