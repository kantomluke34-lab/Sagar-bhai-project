"""WABA campaign imports, personalization, and background delivery."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from xlrd import open_workbook
from xlrd.biffh import XLRDError

from .dm_flows import campaign_entry_choices, normalize_reply
from .repository import CRMRepository
from .waba import CAMPAIGN_MIN_SEND_DELAY, WABAClient, WABAError

LOGGER = logging.getLogger(__name__)
PHONE_HINTS = {"phone", "mobile", "number", "whatsapp", "contact", "cell", "tel", "mob"}
MAX_IMPORT_ROWS = 10_000


def normalize_phone(value: Any) -> str:
    digits = "".join(character for character in str(value or "") if character.isdigit())
    if len(digits) == 10 and digits[0] in "6789":
        digits = "91" + digits
    return digits if 7 <= len(digits) <= 15 else ""


def detect_phone_column(columns: list[str], rows: list[dict[str, str]]) -> str | None:
    for column in columns:
        lowered = column.lower().replace("_", " ").replace("-", " ")
        if any(hint in lowered.split() for hint in PHONE_HINTS):
            return column
    for column in columns:
        sample = [row.get(column, "") for row in rows[:20] if row.get(column, "")]
        if sample and sum(bool(normalize_phone(value)) for value in sample) / len(sample) >= 0.8:
            return column
    return None


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value).strip()


def parse_recipient_file(filename: str, content: bytes) -> dict[str, Any]:
    try:
        return _parse_recipient_file(filename, content)
    except (BadZipFile, InvalidFileException, XLRDError, ParseError, IndexError, KeyError, csv.Error) as exc:
        raise ValueError("This spreadsheet could not be read. Save a fresh copy and try again.") from exc


def _parse_recipient_file(filename: str, content: bytes) -> dict[str, Any]:
    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        text = content.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        columns = [str(column or "").strip() for column in (reader.fieldnames or [])]
        rows = [
            {str(key or "").strip(): _stringify(value) for key, value in row.items()}
            for row in islice(reader, MAX_IMPORT_ROWS + 1)
        ]
    elif suffix in {".xlsx", ".xlsm"}:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            iterator = workbook.active.iter_rows(values_only=True)
            header = next(iterator, ())
            columns = [_stringify(value) or f"column_{index + 1}" for index, value in enumerate(header)]
            rows = [
                {column: _stringify(value) for column, value in zip(columns, values, strict=False)}
                for values in islice(iterator, MAX_IMPORT_ROWS + 1)
            ]
        finally:
            workbook.close()
    elif suffix == ".xls":
        workbook = open_workbook(file_contents=content)
        sheet = workbook.sheet_by_index(0)
        if sheet.nrows == 0:
            raise ValueError("The uploaded file has no header row")
        columns = [
            _stringify(sheet.cell_value(0, index)) or f"column_{index + 1}"
            for index in range(sheet.ncols)
        ]
        rows = [
            {
                columns[index]: _stringify(sheet.cell_value(row_index, index))
                for index in range(sheet.ncols)
            }
            for row_index in range(1, min(sheet.nrows, MAX_IMPORT_ROWS + 2))
        ]
    else:
        raise ValueError("Upload a CSV, XLS, or XLSX file")
    if not columns:
        raise ValueError("The uploaded file has no header row")
    if len(rows) > MAX_IMPORT_ROWS:
        raise ValueError(f"Imports are limited to {MAX_IMPORT_ROWS:,} rows")
    rows = [row for row in rows if any(value for value in row.values())]
    phone_column = detect_phone_column(columns, rows)
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "phone_column": phone_column,
        "valid_phone_count": sum(bool(normalize_phone(row.get(phone_column, ""))) for row in rows)
        if phone_column
        else 0,
    }


def render_parameters(mapping: list[str], variables: dict[str, Any]) -> list[str]:
    lowered = {str(key).lower(): _stringify(value) for key, value in variables.items()}
    rendered: list[str] = []
    for key in mapping:
        value = lowered.get(str(key).lower(), "")
        if not value:
            raise ValueError(f"Missing value for template variable: {key}")
        rendered.append(value)
    return rendered


class CampaignScheduler:
    """Persistent campaign worker. PostgreSQL remains the source of truth."""

    def __init__(
        self,
        repository: CRMRepository,
        waba: WABAClient,
        media_root: str,
        poll_seconds: int = 10,
        dm_flow_engine: Any | None = None,
    ) -> None:
        self.repository = repository
        self.waba = waba
        self.media_root = Path(media_root)
        self.poll_seconds = max(5, poll_seconds)
        self.dm_flow_engine = dm_flow_engine
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    def start(self) -> None:
        self.media_root.mkdir(parents=True, exist_ok=True)
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="waba-campaign-scheduler")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            claimed = None
            try:
                await self.repository.recover_stalled_campaigns()
                claimed = await self.repository.claim_due_campaign()
                if claimed:
                    await self._deliver(claimed)
                    continue
            except asyncio.CancelledError:
                if claimed:
                    await asyncio.shield(
                        self.repository.yield_campaign_run(
                            claimed["campaign"]["id"],
                            claimed["run"]["id"],
                            claimed["run"]["worker_token"],
                            interrupted=True,
                        )
                    )
                raise
            except Exception:
                LOGGER.exception(
                    "campaign_worker_failed", extra={"event": "campaign_worker_failed"}
                )
                if claimed:
                    await self.repository.yield_campaign_run(
                        claimed["campaign"]["id"],
                        claimed["run"]["id"],
                        claimed["run"]["worker_token"],
                        interrupted=True,
                    )
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass

    async def _deliver(self, claimed: dict[str, Any]) -> None:
        campaign = claimed["campaign"]
        run = claimed["run"]
        token = run["worker_token"]
        source_run_id = campaign.get("retry_of_run_id")
        send_delay = max(CAMPAIGN_MIN_SEND_DELAY, float(campaign.get("throttle_seconds") or 0))
        if campaign.get("source_type") == "retry" and not source_run_id:
            await self.repository.fail_campaign_run(
                campaign["id"], run["id"], "Retry history is unavailable. Verify delivery before sending again.",
                token=token,
            )
            return
        template = claimed["template"]
        if str(template.get("status", "")).upper() != "APPROVED":
            await self.repository.fail_campaign_run(
                campaign["id"], run["id"], "Choose an approved Meta template before sending.",
                token=token,
            )
            return
        asset = claimed.get("asset")
        quick_reply_payloads: list[str] | None = None
        if campaign.get("dm_flow_version_id"):
            version = await self.repository.get_dm_flow_version(int(campaign["dm_flow_version_id"]))
            if not version:
                await self.repository.fail_campaign_run(
                    campaign["id"], run["id"], "Published DM flow version is unavailable", token=token
                )
                return
            choices = campaign_entry_choices(version["graph"])
            template_quick_replies = [
                button
                for button in template.get("buttons") or []
                if str(button.get("type", "")).upper() == "QUICK_REPLY"
            ]
            if template_quick_replies:
                labels_match = all(
                    normalize_reply(str(button.get("text") or button.get("title") or ""))
                    == normalize_reply(str(choice.get("label") or ""))
                    for button, choice in zip(template_quick_replies, choices, strict=False)
                )
                if len(template_quick_replies) != len(choices) or not labels_match:
                    await self.repository.fail_campaign_run(
                        campaign["id"],
                        run["id"],
                        "Template quick replies no longer match the published DM flow",
                        token=token,
                    )
                    return
                quick_reply_payloads = [f"dmf:{choice['key']}" for choice in choices]
        media_id: str | None = None
        if template.get("header_format") in {"IMAGE", "VIDEO", "DOCUMENT"}:
            if not asset:
                await self.repository.fail_campaign_run(
                    campaign["id"], run["id"], "Approved media template requires an uploaded file",
                    token=token,
                )
                return
            # Media IDs are not permanent. Re-upload from the durable source
            # file for every run so weekly recurring campaigns cannot age out.
            path = self.media_root / asset["storage_name"]
            try:
                media_id = await self.waba.upload_media(path, asset["mime_type"])
            except (WABAError, OSError):
                await self.repository.fail_campaign_run(
                    campaign["id"], run["id"], "Could not upload the campaign media", token=token
                )
                return
            await self.repository.set_asset_meta_id(asset["id"], media_id)

        for delivery in claimed["deliveries"]:
            if not await self.repository.renew_campaign_lease(campaign["id"], run["id"], token):
                break
            send_started = False

            async def reserve_send(delivery: dict[str, Any] = delivery) -> bool:
                nonlocal send_started
                send_started = await self.repository.reserve_campaign_delivery(
                    campaign["id"], run["id"], token, delivery["delivery_id"], delivery["phone"]
                )
                return send_started

            try:
                parameters = render_parameters(
                    campaign.get("parameter_mapping", []), delivery["variables"]
                )
                wa_id = await self.waba.send_template(
                    delivery["phone"],
                    template["name"],
                    template["language"],
                    parameters,
                    header_type=template.get("header_format"),
                    header_media_id=media_id,
                    header_filename=asset.get("original_name") if asset else None,
                    quick_reply_payloads=quick_reply_payloads,
                    callback_data=f"campaign-delivery:{delivery['delivery_id']}",
                    campaign_delay=send_delay,
                    before_send=reserve_send,
                    template_category=str(template.get("category") or "MARKETING"),
                    business_initiated=True,
                )
                if wa_id is None:
                    continue
                if not wa_id:
                    raise ValueError("Meta returned no message ID; verify delivery before retrying")
                await self.repository.mark_campaign_delivery(
                    delivery["delivery_id"], "accepted", wa_message_id=wa_id, parameters=parameters
                )
                if hasattr(self.repository, "record_outbound_billing_event"):
                    await self.repository.record_outbound_billing_event(
                        wa_id,
                        source="campaign",
                        category=str(template.get("category") or "marketing"),
                        status="accepted",
                    )
                if self.dm_flow_engine and campaign.get("dm_flow_version_id"):
                    try:
                        await self.dm_flow_engine.start_for_delivery(delivery["delivery_id"], wa_id)
                    except Exception:
                        LOGGER.exception(
                            "dm_flow_start_failed",
                            extra={
                                "event": "dm_flow_start_failed",
                                "campaign_id": campaign["id"],
                                "delivery_id": delivery["delivery_id"],
                            },
                        )
            except WABAError as exc:
                if exc.pacing_active or (not send_started and (exc.cooldown_active or exc.code == 131056)):
                    if not exc.cooldown_active:
                        await self.repository.yield_campaign_run(
                            campaign["id"], run["id"], token,
                            retry_after=max(self.poll_seconds, exc.retry_after),
                            interrupted=exc.pacing_active,
                        )
                    else:
                        await self.repository.yield_campaign_run(campaign["id"], run["id"], token)
                    return
                if exc.is_throttle and not exc.outcome_unknown:
                    throttle_message = (
                        "[meta_throttled] Meta temporarily limited this sender. "
                        "Remaining recipients will wait for the cooldown."
                    )
                    await self.repository.mark_campaign_delivery(
                        delivery["delivery_id"], "failed", error=throttle_message, meta_error_code=exc.code
                    )
                    if not exc.cooldown_active:
                        await self.repository.trip_waba_throttle(throttle_message, exc.retry_after)
                    await self.repository.yield_campaign_run(campaign["id"], run["id"], token)
                    return
                await self.repository.mark_campaign_delivery(
                    delivery["delivery_id"],
                    "uncertain" if exc.outcome_unknown else "failed",
                    error=str(exc)[:2000],
                    meta_error_code=exc.code,
                )
            except Exception as exc:
                await self.repository.mark_campaign_delivery(
                    delivery["delivery_id"],
                    "uncertain" if send_started else "failed",
                    error=(
                        "Send result was not recorded; verify delivery with Meta before retrying. "
                        f"{str(exc)[:1800]}"
                        if send_started
                        else str(exc)[:2000]
                    ),
                )
        await self.repository.finish_campaign_run(campaign["id"], run["id"], token)


def infer_media_type(mime_type: str) -> str | None:
    if mime_type in {"image/jpeg", "image/png"}:
        return "IMAGE"
    if mime_type in {"video/mp4", "video/3gpp"}:
        return "VIDEO"
    if mime_type in {
        "application/pdf",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "text/plain",
    }:
        return "DOCUMENT"
    return None
