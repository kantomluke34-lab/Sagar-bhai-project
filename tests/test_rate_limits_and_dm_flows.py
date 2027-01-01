"""Tests for Meta-aligned rate limiting and enhanced DM flow engine / simulator."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mechman_bot.api import build_router
from mechman_bot.auth import create_access_token
from mechman_bot.config import Settings
from mechman_bot.dm_flow_engine import DMFlowEngine
from mechman_bot.dm_flows import FlowGraph, default_graph, simulate_flow
from mechman_bot.rate_limits import (
    DEFAULT_RATE_LIMIT_SETTINGS,
    effective_24h_recipient_cap,
    effective_pair_gap,
    effective_sender_gap,
)
from mechman_bot.waba import WABAClient, WABAError
from mechman_bot.webhook import WebhookProcessor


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
        "meta_webhook_verify_token": "verify",
        "meta_app_secret": "secret",
        "dashboard_auth_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)


def test_meta_portfolio_tier_cap_and_pair_gap_rules() -> None:
    cap, src = effective_24h_recipient_cap(
        {**DEFAULT_RATE_LIMIT_SETTINGS, "detected_portfolio_tier": "TIER_2K", "portfolio_tier_safety_pct": 90}
    )
    assert cap == 1800
    assert src == "meta_tier_2k_90pct"

    cap_250, _ = effective_24h_recipient_cap(
        {**DEFAULT_RATE_LIMIT_SETTINGS, "detected_portfolio_tier": "TIER_250", "portfolio_tier_safety_pct": 90}
    )
    assert cap_250 == 225

    manual_cap, manual_src = effective_24h_recipient_cap(
        {**DEFAULT_RATE_LIMIT_SETTINGS, "detected_portfolio_tier": "TIER_2K", "manual_24h_recipient_cap": 500}
    )
    assert manual_cap == 500
    assert manual_src == "manual_override"

    # Pair gap must never drop below Meta's 6-second rule (error 131056).
    assert effective_pair_gap({"pair_gap_seconds": 2.0}) == 6.0
    assert effective_pair_gap({"pair_gap_seconds": 12.0}) == 12.0
    assert effective_sender_gap({"sender_gap_seconds": 0.5, "max_messages_per_minute": 30}) == 2.0


@pytest.mark.asyncio
async def test_waba_records_marketing_cap_131049_without_tripping_sender_throttle() -> None:
    pacing = AsyncMock()
    pacing.reserve.return_value = (0, None, False)
    client = WABAClient(make_settings(), pacing=pacing)
    client._post = AsyncMock(
        side_effect=WABAError("Healthy ecosystem holdback", code=131049, http_status=400)
    )
    on_throttle = AsyncMock()
    client.set_throttle_hooks(on_throttle, AsyncMock(return_value=False))

    with pytest.raises(WABAError) as caught:
        await client.send_template(
            "919876543210", "promo_tpl", "en_US", template_category="MARKETING"
        )

    assert not caught.value.is_throttle
    pacing.defer_recipient_marketing.assert_awaited_once_with(
        "919876543210", cooldown_hours=24, occurred_at=None
    )
    on_throttle.assert_not_awaited()


@pytest.mark.asyncio
async def test_waba_handles_transient_upgrade_131057_with_60s_backoff() -> None:
    client = WABAClient(make_settings())
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                429,
                json={"error": {"code": 131057, "message": "Throughput upgrade in progress"}},
            )
        )
    )
    on_throttle = AsyncMock()
    client.set_throttle_hooks(on_throttle, AsyncMock(return_value=False))

    with pytest.raises(WABAError) as caught:
        await client._post("phone/messages", {})
    await client.aclose()

    assert caught.value.is_throttle
    assert caught.value.retry_after >= 60
    on_throttle.assert_awaited_once()
    assert on_throttle.await_args.args[1] >= 60


@pytest.mark.asyncio
async def test_webhook_131049_triggers_per_recipient_marketing_cooldown() -> None:
    cfg = make_settings()
    repo = SimpleNamespace(
        update_message_status=AsyncMock(),
        get_rate_limit_settings=AsyncMock(return_value={"marketing_cap_cooldown_hours": 36}),
    )
    waba = SimpleNamespace(
        record_pair_throttle=AsyncMock(),
        record_marketing_cap=AsyncMock(),
    )
    processor = WebhookProcessor(cfg, repo, waba)  # type: ignore[arg-type]

    await processor.process(
        {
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
                                        "id": "wamid.mkt1",
                                        "status": "failed",
                                        "recipient_id": "919876543210",
                                        "timestamp": "1735689600",
                                        "errors": [{"code": 131049, "title": "Ecosystem cap"}],
                                    }
                                ],
                            },
                        }
                    ],
                }
            ]
        }
    )

    waba.record_marketing_cap.assert_awaited_once()
    assert waba.record_marketing_cap.await_args.args[0] == "919876543210"
    assert waba.record_marketing_cap.await_args.kwargs["cooldown_hours"] == 36


def test_rate_limit_api_and_template_sync_rate_limit() -> None:
    cfg = make_settings()
    admin = {"id": 1, "username": "admin", "full_name": "Admin", "role": "admin", "is_active": True, "token_version": 1}
    viewer = {"id": 2, "username": "viewer", "full_name": "Viewer", "role": "viewer", "is_active": True, "token_version": 1}
    rl_state = dict(DEFAULT_RATE_LIMIT_SETTINGS, detected_portfolio_tier="TIER_2K")

    async def save_rl(values):
        rl_state.update(values)
        return dict(rl_state)

    repo = SimpleNamespace(
        get_user_by_id=AsyncMock(side_effect=lambda uid: admin if uid == 1 else viewer),
        get_rate_limit_settings=AsyncMock(side_effect=lambda: dict(rl_state)),
        save_rate_limit_settings=AsyncMock(side_effect=save_rl),
        waba_throttle_status=AsyncMock(return_value={"active": False, "until": None, "reason": None, "backoff_level": 0}),
    )
    pacing = SimpleNamespace(
        status_snapshot=AsyncMock(
            return_value={"active_24h_recipients": 12, "active_pair_deferrals": 1, "active_marketing_caps": 2}
        )
    )
    waba = SimpleNamespace(
        configured=True,
        invalidate_rate_limit_cache=MagicMock(),
        list_meta_templates=AsyncMock(return_value=[]),
    )
    app = FastAPI()
    app.include_router(build_router(cfg, repo, waba, pacing=pacing))  # type: ignore[arg-type]
    client = TestClient(app)

    admin_headers = {"Authorization": f"Bearer {create_access_token(1, 'admin', cfg, token_version=1)}"}
    viewer_headers = {"Authorization": f"Bearer {create_access_token(2, 'viewer', cfg, token_version=1)}"}

    assert client.get("/api/settings/rate-limits").status_code == 401
    res = client.get("/api/settings/rate-limits", headers=viewer_headers)
    assert res.status_code == 200
    assert res.json()["effective"]["recipient_24h_cap"] == 1800
    assert res.json()["live"]["active_marketing_caps"] == 2

    # Viewer cannot update rate limits
    assert (
        client.put(
            "/api/settings/rate-limits",
            headers=viewer_headers,
            json={"pair_gap_seconds": 6, "campaign_delay_seconds": 15},
        ).status_code
        == 403
    )

    # Pair gap below Meta's 6-second rule must be rejected with 422
    assert (
        client.put(
            "/api/settings/rate-limits",
            headers=admin_headers,
            json={"pair_gap_seconds": 3, "campaign_delay_seconds": 10},
        ).status_code
        == 422
    )

    updated = client.put(
        "/api/settings/rate-limits",
        headers=admin_headers,
        json={
            "auto_sync_portfolio_tier": True,
            "portfolio_tier_safety_pct": 80,
            "manual_24h_recipient_cap": 0,
            "sender_gap_seconds": 1.0,
            "pair_gap_seconds": 8.0,
            "campaign_delay_seconds": 15.0,
            "max_messages_per_minute": 20,
            "marketing_cap_cooldown_hours": 48,
            "enforce_cap_on_all_templates": True,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["effective"]["recipient_24h_cap"] == 1600
    assert updated.json()["effective"]["pair_gap_seconds"] == 8.0

    # Template sync route throttles rapid bursts (prevents Meta 80007)
    sync_statuses = [
        client.post("/api/templates/sync", headers=admin_headers).status_code for _ in range(7)
    ]
    assert sync_statuses[:6] == [200] * 6
    assert sync_statuses[6] == 429


def test_dm_flow_validation_for_send_template_save_as_and_lead_stage() -> None:
    bad_stage = {
        "nodes": [
            {"id": "start", "type": "start", "position": {"x": 0, "y": 0}, "config": {}},
            {"id": "wait", "type": "wait_reply", "position": {"x": 0, "y": 100}, "config": {"save_as": "machine_type"}},
            {"id": "upd", "type": "update_contact", "position": {"x": 0, "y": 200}, "config": {"field": "lead_stage", "value": "invalid_stage"}},
            {"id": "end", "type": "end", "position": {"x": 0, "y": 300}, "config": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "wait", "source_handle": "default"},
            {"id": "e2", "source": "wait", "target": "upd", "source_handle": "reply"},
            {"id": "e3", "source": "upd", "target": "end", "source_handle": "default"},
        ],
    }
    with pytest.raises(ValidationError, match="Lead stage must be one of"):
        FlowGraph.model_validate(bad_stage)

    valid_template_flow = {
        "nodes": [
            {"id": "start", "type": "start", "position": {"x": 0, "y": 0}, "config": {}},
            {"id": "wait", "type": "wait_reply", "position": {"x": 0, "y": 100}, "config": {"save_as": "machine_type", "timeout_minutes": 1500}},
            {"id": "tpl", "type": "send_template", "position": {"x": 200, "y": 200}, "config": {"template_id": 5, "parameters": ["{{name}}"]}},
            {"id": "end", "type": "end", "position": {"x": 0, "y": 300}, "config": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "wait", "source_handle": "default"},
            {"id": "e2", "source": "wait", "target": "end", "source_handle": "reply"},
            {"id": "e3", "source": "wait", "target": "tpl", "source_handle": "timeout"},
            {"id": "e4", "source": "tpl", "target": "end", "source_handle": "default"},
        ],
    }
    validated = FlowGraph.model_validate(valid_template_flow)
    assert len(validated.nodes) == 4


def test_simulate_flow_captures_variables_and_handles_timeout_and_escape() -> None:
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "position": {"x": 0, "y": 0}, "config": {}},
            {
                "id": "reply",
                "type": "reply_router",
                "position": {"x": 0, "y": 120},
                "config": {
                    "save_as": "interest_choice",
                    "timeout_minutes": 120,
                    "choices": [
                        {"key": "yes", "label": "Yes", "aliases": ["y"]},
                        {"key": "no", "label": "No", "aliases": ["n"]},
                    ],
                },
            },
            {"id": "ask_city", "type": "wait_reply", "position": {"x": -100, "y": 240}, "config": {"save_as": "city"}},
            {"id": "thanks", "type": "send_text", "position": {"x": -100, "y": 360}, "config": {"text": "Got {{city}} ({{interest_choice}}), {{name}}!"}},
            {"id": "end", "type": "end", "position": {"x": 0, "y": 480}, "config": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "reply", "source_handle": "default"},
            {"id": "e2", "source": "reply", "target": "ask_city", "source_handle": "yes"},
            {"id": "e3", "source": "reply", "target": "end", "source_handle": "no"},
            {"id": "e4", "source": "reply", "target": "end", "source_handle": "timeout"},
            {"id": "e5", "source": "ask_city", "target": "thanks", "source_handle": "reply"},
            {"id": "e6", "source": "thanks", "target": "end", "source_handle": "default"},
        ],
    }

    sim = simulate_flow(graph, replies=["Yes", "Vadodara"])
    assert sim["status"] == "completed"
    assert sim["variables"]["interest_choice"] == "yes"
    assert sim["variables"]["city"] == "Vadodara"
    assert any(step.get("message") == "Got Vadodara (yes), Asha Patel!" for step in sim["steps"])

    escape = simulate_flow(graph, replies=["human"])
    assert escape["status"] == "handed_off"

    timed_out = simulate_flow(graph, replies=["__timeout__"])
    assert timed_out["status"] == "completed"


@pytest.mark.asyncio
async def test_dm_flow_engine_24h_template_fallback_and_retry_prompt_and_escape() -> None:
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "position": {"x": 0, "y": 0}, "config": {}},
            {
                "id": "reply",
                "type": "reply_router",
                "position": {"x": 0, "y": 100},
                "config": {
                    "save_as": "choice_saved",
                    "retry_prompt": "Please reply Yes or No.",
                    "max_retries": 1,
                    "choices": [
                        {"key": "yes", "label": "Yes", "aliases": ["y"]},
                        {"key": "no", "label": "No", "aliases": ["n"]},
                    ],
                },
            },
            {
                "id": "msg",
                "type": "send_text",
                "position": {"x": 0, "y": 200},
                "config": {
                    "text": "Hello {{name}}",
                    "fallback_template_id": 9,
                    "fallback_parameters": ["{{name}}"],
                },
            },
            {"id": "end", "type": "end", "position": {"x": 0, "y": 300}, "config": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "reply", "source_handle": "default"},
            {"id": "e2", "source": "reply", "target": "msg", "source_handle": "yes"},
            {"id": "e3", "source": "reply", "target": "end", "source_handle": "no"},
            {"id": "e4", "source": "msg", "target": "end", "source_handle": "default"},
        ],
    }

    state = {
        "id": 77,
        "current_node_id": "reply",
        "status": "waiting_reply",
        "variables": {"name": "Asha"},
        "graph": graph,
        "phone": "919876543210",
        "conversation_id": 12,
    }
    events: list[str] = []

    async def set_state(_eid, **changes):
        for k in ("current_node_id", "status", "variables", "wake_at", "error"):
            if k in changes:
                state[k] = changes[k]
        if changes.get("event_type"):
            events.append(changes["event_type"])
        return deepcopy(state)

    repo = SimpleNamespace(
        get_conversation=AsyncMock(return_value={"id": 12, "contact_id": 3, "is_taken_over": False}),
        set_dm_flow_execution_state=AsyncMock(side_effect=set_state),
        get_dm_flow_execution=AsyncMock(side_effect=lambda _eid: deepcopy(state)),
        add_dm_flow_execution_event=AsyncMock(side_effect=lambda _eid, ev, **kw: events.append(ev)),
        within_service_window=AsyncMock(return_value=True),
        add_message=AsyncMock(),
        record_outbound_billing_event=AsyncMock(),
        set_takeover=AsyncMock(),
        get_template=AsyncMock(
            return_value={
                "id": 9,
                "name": "reengage_utility",
                "language": "en_US",
                "category": "UTILITY",
                "status": "APPROVED",
                "body": "Hi {{1}}, following up on your enquiry.",
            }
        ),
        contact_opted_in=AsyncMock(return_value=True),
    )
    waba = SimpleNamespace(
        send_text=AsyncMock(return_value="wamid.retry1"),
        send_template=AsyncMock(return_value="wamid.fallback1"),
    )
    engine = DMFlowEngine(repo, waba)  # type: ignore[arg-type]

    # 1. Unmatched reply triggers polite retry_prompt inside 24h window
    res = await engine._advance(deepcopy(state), inbound={"text": "huh?", "payload": None})
    assert res is not None and res["status"] == "waiting_reply"
    waba.send_text.assert_awaited_once_with("919876543210", "Please reply Yes or No.")
    assert "reply_reprompted" in events

    # 2. Now simulate 24h service window CLOSED and customer replies "Yes" -> uses fallback template!
    repo.within_service_window.return_value = False
    completed = await engine._advance(deepcopy(state), inbound={"text": "Yes", "payload": None})
    assert completed is not None and completed["status"] == "completed"
    assert completed["variables"]["choice_saved"] == "yes"
    waba.send_template.assert_awaited_once_with(
        "919876543210",
        "reengage_utility",
        "en_US",
        ["Asha"],
        template_category="UTILITY",
        business_initiated=True,
    )
    assert "template_fallback_sent" in events

    # 3. Escape keyword "human" triggers takeover cleanly
    state["current_node_id"] = "reply"
    state["status"] = "waiting_reply"
    handed = await engine._advance(deepcopy(state), inbound={"text": "human", "payload": None})
    assert handed is not None and handed["status"] == "handed_off"
    repo.set_takeover.assert_awaited_once_with(12, True)


def test_dm_flow_simulate_cancel_and_resume_api_routes() -> None:
    cfg = make_settings()
    admin = {"id": 1, "username": "admin", "full_name": "Admin", "role": "admin", "is_active": True, "token_version": 1}
    viewer = {"id": 2, "username": "viewer", "full_name": "Viewer", "role": "viewer", "is_active": True, "token_version": 1}

    repo = SimpleNamespace(
        get_user_by_id=AsyncMock(side_effect=lambda uid: admin if uid == 1 else viewer),
        cancel_dm_flow_execution=AsyncMock(return_value={"id": 5, "status": "cancelled"}),
        resume_dm_flow_execution=AsyncMock(return_value={"id": 5, "status": "processing_start"}),
        dm_flow_execution_events=AsyncMock(return_value=[]),
    )
    app = FastAPI()
    app.include_router(build_router(cfg, repo, SimpleNamespace(configured=True)))  # type: ignore[arg-type]
    client = TestClient(app)

    admin_headers = {"Authorization": f"Bearer {create_access_token(1, 'admin', cfg, token_version=1)}"}
    viewer_headers = {"Authorization": f"Bearer {create_access_token(2, 'viewer', cfg, token_version=1)}"}

    assert client.post("/api/dm-flows/simulate", headers=viewer_headers, json={"graph": default_graph(), "replies": ["Yes"]}).status_code == 403
    sim = client.post("/api/dm-flows/simulate", headers=admin_headers, json={"graph": default_graph(), "replies": ["Yes"]})
    assert sim.status_code == 200
    assert sim.json()["status"] == "completed"

    assert client.post("/api/dm-flows/executions/5/cancel", headers=viewer_headers).status_code == 403
    assert client.post("/api/dm-flows/executions/5/cancel", headers=admin_headers).status_code == 200
    assert client.post("/api/dm-flows/executions/5/resume", headers=admin_headers).status_code == 200
