from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from mechman_bot.webhook import WebhookProcessor


class FakeSettings:
    public_booking_url = "https://example.com/book"
    meta_phone_number_id = "1000000"
    legacy_cam_bot_enabled = True


class FakeRepository:
    def __init__(self, taken_over: bool = False) -> None:
        self.taken_over = taken_over
        self.messages = []
        self.state = None
        self.reply_jobs = []

    async def update_message_status(
        self, message_id, status, error=None, error_code=None, error_subcode=None
    ):
        self.messages.append(("status", message_id, status, error, error_code, error_subcode))

    async def upsert_conversation(self, phone, display_name):
        return {"id": 1, "phone": phone, "bot_state": {}, "is_taken_over": self.taken_over}

    async def get_conversation(self, conversation_id):
        return {
            "id": conversation_id, "phone": "919999999999",
            "bot_state": self.state, "is_taken_over": self.taken_over,
        }

    async def claim_bot_reply(self):
        return self.reply_jobs.pop(0) if self.reply_jobs else None

    async def finish_bot_reply(self, message_id, status, error=None):
        pass

    async def add_message(self, conversation_id, **values):
        if any(
            item[0] == "inbound" and item[1].get("wa_message_id") == values.get("wa_message_id")
            for item in self.messages
            if isinstance(item, tuple)
        ):
            return None
        self.messages.append((values["direction"], values))
        if values.get("bot_state") is not None:
            self.state = values["bot_state"]
        if values.get("queue_bot_reply"):
            self.reply_jobs.append({
                **values, "id": len(self.messages), "conversation_id": conversation_id,
                "metadata_json": values["metadata"],
            })
        return values


class FakeWABA:
    def __init__(self) -> None:
        self.sent = []

    async def send_text(self, phone, message, *, before_send):
        if not await before_send():
            return None
        self.sent.append((phone, message))
        return f"wamid.{len(self.sent)}"


class ClaimingFlowEngine:
    def __init__(self) -> None:
        self.inbound = None

    async def handle_inbound(self, **values):
        self.inbound = values
        return True


def payload(message_id="wamid.in.1"):
    return {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"wa_id": "919999999999", "profile": {"name": "Dev"}}],
                            "messages": [
                                {
                                    "id": message_id,
                                    "from": "919999999999",
                                    "timestamp": str(int(datetime.now(UTC).timestamp())),
                                    "type": "text",
                                    "text": {"body": "hi"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }


@pytest.mark.asyncio
async def test_inbound_message_is_logged_and_bot_replies() -> None:
    repository = FakeRepository()
    waba = FakeWABA()
    processor = WebhookProcessor(FakeSettings(), repository, waba)
    await processor.process(payload())
    assert not waba.sent
    assert await processor.process_next_reply()
    assert repository.state["stage"] == "welcome"
    assert waba.sent and waba.sent[0][0] == "919999999999"
    assert any(item[0] == "outbound" for item in repository.messages)


@pytest.mark.asyncio
async def test_takeover_logs_inbound_without_bot_reply() -> None:
    repository = FakeRepository(taken_over=True)
    waba = FakeWABA()
    processor = WebhookProcessor(FakeSettings(), repository, waba)
    await processor.process(payload())
    assert not await processor.process_next_reply()
    assert not waba.sent
    assert repository.state is None


@pytest.mark.asyncio
async def test_campaign_flow_claims_reply_before_general_bot() -> None:
    repository = FakeRepository()
    waba = FakeWABA()
    flow = ClaimingFlowEngine()
    processor = WebhookProcessor(FakeSettings(), repository, waba, flow)
    event = payload("wamid.in.flow")
    message = event["entry"][0]["changes"][0]["value"]["messages"][0]
    message.update(
        {
            "type": "interactive",
            "interactive": {"button_reply": {"id": "dmf:yes", "title": "Yes"}},
            "context": {"id": "wamid.campaign"},
        }
    )

    await processor.process(event)
    assert await processor.process_next_reply()

    assert flow.inbound == {
        "phone": "919999999999",
        "conversation_id": 1,
        "message_id": "wamid.in.flow",
        "text": "Yes",
        "payload": "dmf:yes",
        "context_message_id": "wamid.campaign",
    }
    assert not waba.sent
    assert repository.state is None


@pytest.mark.asyncio
async def test_delivery_failure_preserves_meta_error_detail() -> None:
    repository = FakeRepository()
    processor = WebhookProcessor(FakeSettings(), repository, FakeWABA())
    await processor.process(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "statuses": [
                                    {
                                        "id": "wamid.failed",
                                        "status": "failed",
                                        "errors": [
                                            {
                                                "code": 131048,
                                                "error_subcode": 2494010,
                                                "title": "Delivery failed",
                                                "error_data": {"details": "Recipient is not valid"},
                                            }
                                        ],
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    )
    assert repository.messages == [
        (
            "status",
            "wamid.failed",
            "failed",
            "Recipient is not valid",
            131048,
            2494010,
        )
    ]


@pytest.mark.asyncio
async def test_pair_limit_webhook_scopes_cooldown_to_sender_and_recipient() -> None:
    repository = FakeRepository()
    waba = AsyncMock()
    processor = WebhookProcessor(FakeSettings(), repository, waba)
    receipt = {
        "id": "wamid.pair",
        "status": "failed",
        "recipient_id": "919999999999",
        "timestamp": "1793491200",
        "errors": [{"code": 131056}],
    }
    await processor._process_statuses([receipt], "other-sender")
    waba.record_pair_throttle.assert_not_awaited()
    await processor._process_statuses([receipt], FakeSettings.meta_phone_number_id)

    waba.record_pair_throttle.assert_awaited_once_with(
        "919999999999", occurred_at=datetime.fromtimestamp(1793491200, UTC)
    )
    assert repository.messages[-1] == ("status", "wamid.pair", "failed", None, 131056, None)
