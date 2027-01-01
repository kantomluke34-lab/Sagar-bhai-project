import io
from unittest.mock import AsyncMock

import pytest
from openpyxl import Workbook

from mechman_bot.api import CampaignCreate
from mechman_bot.campaigns import (
    CampaignScheduler,
    infer_media_type,
    parse_recipient_file,
    render_parameters,
)
from mechman_bot.dm_flows import default_graph
from mechman_bot.waba import WABAError


async def _mock_send(*args, before_send, **kwargs):
    return "wamid.campaign.1" if await before_send() else None


@pytest.mark.parametrize("filename", ["invalid.xls", "invalid.xlsx"])
def test_invalid_spreadsheet_returns_a_user_error(filename) -> None:
    with pytest.raises(ValueError, match="could not be read"):
        parse_recipient_file(filename, b"invalid spreadsheet")
    assert infer_media_type("application/zip") is None


def test_saved_audience_campaign_accepts_blank_irrelevant_consent_fields() -> None:
    payload = CampaignCreate.model_validate(
        {
            "name": "Saved audience campaign",
            "template_id": 1,
            "source_type": "list",
            "list_id": 7,
            "expected_recipient_count": 3,
            "scheduled_at": "2027-01-01T10:00:00+05:30",
            "consent_source": "",
            "consent_evidence": "",
        }
    )

    assert payload.throttle_seconds == 10
    assert payload.consent_source is None
    assert payload.consent_evidence is None


def test_csv_import_detects_phone_and_preserves_personalization_columns() -> None:
    result = parse_recipient_file(
        "recipients.csv",
        b"Customer Name,Mobile,City\nAsha,+91 98765 43210,Vadodara\nDev,919999999999,Surat\n",
    )
    assert result["phone_column"] == "Mobile"
    assert result["valid_phone_count"] == 2
    assert result["rows"][0]["Customer Name"] == "Asha"


def test_xlsx_import_and_case_insensitive_parameter_mapping() -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Phone", "Name", "Product"])
    sheet.append([919876543210, "Asha", "PowerMill"])
    content = io.BytesIO()
    workbook.save(content)

    result = parse_recipient_file("recipients.xlsx", content.getvalue())
    assert result["row_count"] == 1
    assert result["phone_column"] == "Phone"
    assert render_parameters(["name", "PRODUCT"], result["rows"][0]) == [
        "Asha",
        "PowerMill",
    ]


def test_parameter_mapping_rejects_missing_values() -> None:
    with pytest.raises(ValueError, match="Missing value"):
        render_parameters(["name", "city"], {"name": "Asha", "city": ""})


@pytest.mark.asyncio
async def test_campaign_does_not_send_after_consent_is_revoked(tmp_path) -> None:
    repository = AsyncMock()
    repository.reserve_campaign_delivery.return_value = False
    waba = AsyncMock()
    waba.send_template.side_effect = _mock_send
    scheduler = CampaignScheduler(repository, waba, str(tmp_path))
    await scheduler._deliver(
        {
            "campaign": {"id": 1, "parameter_mapping": [], "throttle_seconds": 0},
            "run": {"id": 2, "worker_token": "worker"},
            "template": {"status": "APPROVED", "name": "welcome", "language": "en"},
            "deliveries": [
                {"delivery_id": 3, "contact_id": 4, "phone": "919876543210", "variables": {}}
            ],
        }
    )
    repository.reserve_campaign_delivery.assert_awaited_once_with(
        1, 2, "worker", 3, "919876543210"
    )
    repository.mark_campaign_delivery.assert_not_awaited()


@pytest.mark.asyncio
async def test_campaign_delivery_starts_its_pinned_flow_execution(tmp_path) -> None:
    repository = AsyncMock()
    repository.get_dm_flow_version.return_value = {"id": 9, "graph": default_graph()}
    repository.contact_opted_in.return_value = True
    waba = AsyncMock()
    waba.send_template.side_effect = _mock_send
    flow_engine = AsyncMock()
    scheduler = CampaignScheduler(
        repository,
        waba,
        str(tmp_path),
        dm_flow_engine=flow_engine,
    )
    claimed = {
        "campaign": {
            "id": 1,
            "dm_flow_version_id": 9,
            "parameter_mapping": [],
            "throttle_seconds": 0,
        },
        "run": {"id": 2, "worker_token": "worker"},
        "template": {
            "status": "APPROVED",
            "name": "campaign_reply",
            "language": "en_US",
            "buttons": [
                {"type": "QUICK_REPLY", "text": "Yes"},
                {"type": "QUICK_REPLY", "text": "No"},
            ],
        },
        "deliveries": [
            {
                "delivery_id": 3,
                "contact_id": 4,
                "phone": "919876543210",
                "variables": {},
            }
        ],
    }

    await scheduler._deliver(claimed)

    assert waba.send_template.await_args.kwargs["quick_reply_payloads"] == [
        "dmf:yes",
        "dmf:no",
    ]
    repository.mark_campaign_delivery.assert_awaited_once_with(
        3,
        "accepted",
        wa_message_id="wamid.campaign.1",
        parameters=[],
    )
    flow_engine.start_for_delivery.assert_awaited_once_with(3, "wamid.campaign.1")
    repository.finish_campaign_run.assert_awaited_once_with(1, 2, "worker")


@pytest.mark.asyncio
async def test_meta_throttle_stops_remaining_campaign_deliveries(tmp_path) -> None:
    repository = AsyncMock()
    repository.contact_opted_in.return_value = True
    waba = AsyncMock()
    async def throttled_send(*args, before_send, **kwargs):
        assert await before_send()
        raise WABAError("Meta rate limit", code=130429, http_status=429)

    waba.send_template.side_effect = throttled_send
    scheduler = CampaignScheduler(repository, waba, str(tmp_path))
    claimed = {
        "campaign": {"id": 1, "parameter_mapping": [], "throttle_seconds": 0},
        "run": {"id": 2, "worker_token": "worker"},
        "template": {"status": "APPROVED", "name": "welcome", "language": "en_US"},
        "deliveries": [
            {
                "delivery_id": 3,
                "contact_id": 4,
                "phone": "919876543210",
                "variables": {},
            },
            {
                "delivery_id": 5,
                "contact_id": 6,
                "phone": "919876543211",
                "variables": {},
            },
        ],
    }

    await scheduler._deliver(claimed)

    waba.send_template.assert_awaited_once()
    error = repository.mark_campaign_delivery.await_args.kwargs["error"]
    assert error.startswith("[meta_throttled]")
    repository.yield_campaign_run.assert_awaited_once_with(1, 2, "worker")
    repository.finish_campaign_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_throttle_circuit_stops_before_next_send(tmp_path) -> None:
    repository = AsyncMock()
    waba = AsyncMock()
    waba.send_template.side_effect = WABAError("Cooldown", cooldown_active=True)
    scheduler = CampaignScheduler(repository, waba, str(tmp_path))

    await scheduler._deliver(
        {
            "campaign": {"id": 1, "parameter_mapping": [], "throttle_seconds": 0},
            "run": {"id": 2, "worker_token": "worker"},
            "template": {"status": "APPROVED", "name": "welcome", "language": "en_US"},
            "deliveries": [
                {
                    "delivery_id": 3,
                    "contact_id": 4,
                    "phone": "919876543210",
                    "variables": {},
                }
            ],
        }
    )

    repository.reserve_campaign_delivery.assert_not_awaited()
    repository.mark_campaign_delivery.assert_not_awaited()
    repository.yield_campaign_run.assert_awaited_once_with(1, 2, "worker")


@pytest.mark.asyncio
async def test_campaign_rejects_flow_when_template_reply_labels_do_not_match(tmp_path) -> None:
    repository = AsyncMock()
    repository.get_dm_flow_version.return_value = {"id": 9, "graph": default_graph()}
    waba = AsyncMock()
    waba.send_template.side_effect = _mock_send
    scheduler = CampaignScheduler(repository, waba, str(tmp_path))

    await scheduler._deliver(
        {
            "campaign": {"id": 1, "dm_flow_version_id": 9},
            "run": {"id": 2, "worker_token": "worker"},
            "template": {
            "status": "APPROVED",
                "name": "campaign_reply",
                "language": "en_US",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": "Maybe"},
                    {"type": "QUICK_REPLY", "text": "No"},
                ],
            },
            "deliveries": [],
        }
    )

    waba.send_template.assert_not_awaited()
    repository.fail_campaign_run.assert_awaited_once_with(
        1,
        2,
        "Template quick replies no longer match the published DM flow",
        token="worker",
    )
