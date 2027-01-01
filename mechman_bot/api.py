"""HTTP API for the Mechman meeting CRM."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import string
import uuid
from collections import deque
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field, field_validator, model_validator

from .auth import create_access_token, current_user_dependency, hash_password, verify_password
from .billing import BillingSyncScheduler
from .campaigns import infer_media_type, normalize_phone, parse_recipient_file, render_parameters
from .config import Settings
from .dm_flows import (
    DMFlowCommand,
    DMFlowCreate,
    DMFlowUpdate,
    FlowGraph,
    campaign_entry_choices,
    normalize_reply,
    simulate_flow,
)
from .rate_limits import (
    META_COEXISTENCE_MPS,
    META_DEFAULT_MPS,
    META_MIN_PAIR_GAP_SECONDS,
    META_PORTFOLIO_TIER_LIMITS,
    META_UPGRADED_MPS,
    effective_24h_recipient_cap,
    effective_campaign_delay,
    effective_max_messages_per_minute,
    effective_pair_gap,
    effective_sender_gap,
)
from .repository import CRMRepository
from .send_pacing import SendPacing
from .waba import CAMPAIGN_MIN_SEND_DELAY, WABAClient, WABAError

IST = ZoneInfo("Asia/Kolkata")
BUSINESS_START = time(9, 0)
BUSINESS_END = time(18, 30)
BOOKING_HORIZON_DAYS = 60
BOOKING_STEP_MINUTES = 30


class LoginRateLimiter:
    """Small bounded login throttle for the single-admin dashboard."""

    def __init__(self, max_failures: int = 5, window_seconds: int = 60) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, key: str) -> int | None:
        now = monotonic()
        async with self._lock:
            attempts = self._failures.setdefault(key, deque())
            while attempts and now - attempts[0] >= self.window_seconds:
                attempts.popleft()
            if len(attempts) >= self.max_failures:
                return max(1, int(self.window_seconds - (now - attempts[0])))
            attempts.append(now)
            if len(self._failures) > 10_000:
                stale = [
                    item_key
                    for item_key, values in self._failures.items()
                    if not values or now - values[-1] >= self.window_seconds
                ]
                for item_key in stale:
                    self._failures.pop(item_key, None)
            return None

    async def clear(self, key: str) -> None:
        async with self._lock:
            self._failures.pop(key, None)


MEETING_STATUSES = {"requested", "confirmed", "scheduled", "completed", "cancelled", "no_show"}
LEAD_STAGES = {"new", "qualified", "proposal", "won", "lost"}


class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=10, max_length=256)
    confirm_password: str = Field(min_length=10, max_length=256)

    @model_validator(mode="after")
    def passwords_match(self) -> PasswordChange:
        if self.new_password != self.confirm_password:
            raise ValueError("New passwords do not match")
        if self.new_password == self.current_password:
            raise ValueError("New password must be different from the current password")
        return self


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
UPLOAD_CHUNK_BYTES = 64 * 1024


async def _read_bounded_upload(upload: UploadFile, max_bytes: int, label: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"{label} is limited to {max_bytes // (1024 * 1024)} MB",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _matches_magic_bytes(content: bytes, mime_type: str) -> bool:
    if mime_type == "image/jpeg":
        return content.startswith(b"\xff\xd8\xff")
    if mime_type == "image/png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "application/pdf":
        return content.startswith(b"%PDF-")
    if mime_type in {"video/mp4", "video/3gpp"}:
        return len(content) >= 8 and content[4:8] == b"ftyp"
    if mime_type in {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }:
        return content.startswith(b"PK\x03\x04")
    if mime_type in {
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
    }:
        return content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    if mime_type == "text/plain":
        try:
            content[:4096].decode("utf-8")
            return b"\x00" not in content[:4096]
        except UnicodeDecodeError:
            return False
    return False


class PublicMeetingCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    phone: str = Field(min_length=8, max_length=32)
    email: str = Field(min_length=5, max_length=255)
    company: str = Field(default="", max_length=200)
    city: str = Field(default="", max_length=120)
    meeting_date: date
    start_time: time
    interest: str = Field(default="General enquiry", max_length=255)
    purpose: str = Field(default="Meeting requested through the booking form", max_length=2000)

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        cleaned = value.strip()
        if not EMAIL_PATTERN.fullmatch(cleaned):
            raise ValueError("Enter a valid email address")
        return cleaned

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value: str) -> str:
        digits = "".join(character for character in value if character.isdigit())
        if len(digits) == 10 and digits[0] in "6789":
            digits = "91" + digits
        if not 8 <= len(digits) <= 15:
            raise ValueError("Enter a valid phone number")
        return digits


class MeetingUpdate(BaseModel):
    status: str | None = None
    lead_stage: str | None = None
    expected_contact_lead_stage: Literal["new", "qualified", "proposal", "won", "lost"] | None = None
    assigned_to: str | None = Field(default=None, max_length=160)
    notes: str | None = Field(default=None, max_length=5000)
    start_at: datetime | None = None
    end_at: datetime | None = None
    meeting_mode: str | None = Field(default=None, max_length=100)

    @field_validator("status")
    @classmethod
    def valid_status(cls, value: str | None) -> str | None:
        if value is not None and value not in MEETING_STATUSES:
            raise ValueError("Invalid meeting status")
        return value

    @field_validator("lead_stage")
    @classmethod
    def valid_stage(cls, value: str | None) -> str | None:
        if value is not None and value not in LEAD_STAGES:
            raise ValueError("Invalid CRM stage")
        return value


class AdminMeetingCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    phone: str = Field(min_length=8, max_length=32)
    email: str | None = Field(default=None, max_length=255)
    company: str = Field(default="", max_length=200)
    interest: str = Field(default="General enquiry", max_length=255)
    purpose: str = Field(default="", max_length=2000)
    meeting_mode: str = Field(default="Phone call", max_length=100)
    start_at: datetime
    end_at: datetime
    status: Literal["requested", "confirmed", "scheduled", "completed", "cancelled", "no_show"] = (
        "scheduled"
    )
    lead_stage: Literal["new", "qualified", "proposal", "won", "lost"] = "new"

    @field_validator("phone")
    @classmethod
    def valid_phone(cls, value: str) -> str:
        return PublicMeetingCreate.normalize_phone(value)

    @model_validator(mode="after")
    def valid_times(self) -> AdminMeetingCreate:
        if (
            self.start_at.tzinfo is None
            or self.end_at.tzinfo is None
            or self.end_at <= self.start_at
        ):
            raise ValueError("Choose a valid start and end time with a timezone")
        return self


class ManualMessage(BaseModel):
    text: str | None = Field(default=None, max_length=4096)
    template_id: int | None = None
    parameters: list[str] = Field(default_factory=list, max_length=10)


class TemplateButton(BaseModel):
    type: Literal["QUICK_REPLY"] = "QUICK_REPLY"
    text: str = Field(min_length=1, max_length=20)


class TemplateDraft(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9_]+$", min_length=3, max_length=512)
    language: str = Field(default="en_US", max_length=20)
    category: Literal["UTILITY", "MARKETING", "AUTHENTICATION"] = "UTILITY"
    header: str | None = Field(default=None, max_length=60)
    body: str = Field(min_length=1, max_length=1024)
    footer: str | None = Field(default=None, max_length=60)
    buttons: list[TemplateButton] = Field(default_factory=list, max_length=3)
    variables: list[str] = Field(default_factory=list)
    header_format: Literal["NONE", "TEXT", "IMAGE", "VIDEO", "DOCUMENT"] = "NONE"
    header_sample_handle: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def examples_match_body_variables(self) -> TemplateDraft:
        placeholders = [int(value) for value in re.findall(r"\{\{(\d+)\}\}", self.body)]
        expected = list(range(1, max(placeholders, default=0) + 1))
        if sorted(set(placeholders)) != expected:
            raise ValueError("Body variables must be sequential: {{1}}, {{2}}, and so on")
        if len(self.variables) != len(expected):
            raise ValueError("Provide one variable example for each body variable")
        if self.header_format == "TEXT" and not self.header:
            raise ValueError("Enter header text or choose no header")
        if self.header_format in {"IMAGE", "VIDEO", "DOCUMENT"}:
            if not self.header_sample_handle:
                raise ValueError("Upload a sample file for the media header")
            if self.header:
                raise ValueError("Media headers cannot include header text")
        return self


class RecipientListDraft(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=1000)
    list_type: Literal["static"] = "static"
    member_ids: list[int] = Field(min_length=1, max_length=10_000)


class CampaignRecipientInput(BaseModel):
    phone: str
    name: str | None = Field(default=None, max_length=160)
    variables: dict[str, Any] = Field(default_factory=dict)

    @field_validator("phone")
    @classmethod
    def valid_phone(cls, value: str) -> str:
        normalized = normalize_phone(value)
        if not normalized:
            raise ValueError("Enter a 7-15 digit international phone number")
        return normalized


class CampaignCreate(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    template_id: int
    source_type: Literal["csv", "paste", "list"]
    list_id: int | None = None
    expected_recipient_count: int | None = Field(default=None, ge=1)
    recipients: list[CampaignRecipientInput] = Field(default_factory=list, max_length=10_000)
    consent_confirmed: bool = False
    consent_source: str | None = Field(default=None, max_length=120)
    consent_captured_at: datetime | None = None
    consent_evidence: str | None = Field(default=None, min_length=3, max_length=500)
    schedule_type: Literal["once", "daily", "weekly"] = "once"
    scheduled_at: datetime
    parameter_mapping: list[str] = Field(default_factory=list, max_length=20)
    asset_id: int | None = None
    dm_flow_version_id: int | None = None
    throttle_seconds: float = Field(default=CAMPAIGN_MIN_SEND_DELAY, ge=6, le=60)

    @field_validator("consent_source", "consent_evidence", mode="before")
    @classmethod
    def normalize_blank_optional_consent(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def validate_source(self) -> CampaignCreate:
        if self.source_type == "list" and not self.list_id:
            raise ValueError("Choose a CRM audience")
        if self.source_type in {"csv", "paste"}:
            if not self.recipients:
                raise ValueError("Add at least one valid recipient")
            if (
                not self.consent_confirmed
                or not self.consent_source
                or not self.consent_captured_at
                or not self.consent_evidence
            ):
                raise ValueError(
                    "Recipients require consent confirmation, source, date, and evidence reference"
                )
        return self


class ContactConsentUpdate(BaseModel):
    status: Literal["unknown", "opted_in", "opted_out"]
    source: str | None = Field(default=None, max_length=120)
    captured_at: datetime | None = None
    expected_phone: str | None = Field(default=None, min_length=7, max_length=32)

    @model_validator(mode="after")
    def require_opt_in_evidence(self) -> ContactConsentUpdate:
        if self.status == "opted_in" and (not self.source or not self.captured_at):
            raise ValueError("Opt-in requires a consent source and captured date")
        return self


class ContactInput(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    phone: str = Field(min_length=8, max_length=32)
    email: str | None = Field(default=None, max_length=255)
    company: str | None = Field(default=None, max_length=200)
    designation: str | None = Field(default=None, max_length=160)
    city: str | None = Field(default=None, max_length=120)
    source: str = Field(default="manual", max_length=40)
    lead_stage: Literal["new", "qualified", "proposal", "won", "lost"] = "new"
    lead_status: Literal["open", "completed"] = "open"
    assigned_to: str | None = Field(default=None, max_length=160)
    notes: str | None = Field(default=None, max_length=5000)

    @field_validator("phone")
    @classmethod
    def valid_phone(cls, value: str) -> str:
        return PublicMeetingCreate.normalize_phone(value)


DEAL_STAGE_VALUES = Literal["new", "qualified", "demo_scheduled", "proposal", "won", "lost"]
TASK_TYPE_VALUES = Literal["call", "whatsapp", "demo", "quote", "site_visit", "renewal"]
TASK_PRIORITY_VALUES = Literal["low", "medium", "high"]
TASK_STATUS_VALUES = Literal["open", "done"]


class DealCreate(BaseModel):
    contact_id: int | None = Field(default=None, ge=1)
    title: str = Field(min_length=2, max_length=200)
    company: str | None = Field(default=None, max_length=200)
    product_line: str = Field(default="Autodesk CAM", min_length=1, max_length=80)
    seat_count: int = Field(default=1, ge=1, le=10_000)
    value_inr: float = Field(default=0.0, ge=0, le=1_000_000_000)
    stage: DEAL_STAGE_VALUES = "new"
    probability: int | None = Field(default=None, ge=0, le=100)
    owner_name: str | None = Field(default=None, max_length=160)
    expected_close_date: datetime | None = None
    lost_reason: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=5000)

    @field_validator("title", "product_line")
    @classmethod
    def clean_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value cannot be blank")
        return cleaned


class DealUpdate(BaseModel):
    contact_id: int | None = Field(default=None, ge=1)
    title: str | None = Field(default=None, min_length=2, max_length=200)
    company: str | None = Field(default=None, max_length=200)
    product_line: str | None = Field(default=None, min_length=1, max_length=80)
    seat_count: int | None = Field(default=None, ge=1, le=10_000)
    value_inr: float | None = Field(default=None, ge=0, le=1_000_000_000)
    stage: DEAL_STAGE_VALUES | None = None
    probability: int | None = Field(default=None, ge=0, le=100)
    owner_name: str | None = Field(default=None, max_length=160)
    expected_close_date: datetime | None = None
    lost_reason: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=5000)

    @field_validator("title", "product_line")
    @classmethod
    def clean_optional_non_empty(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value cannot be blank")
        return cleaned

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> DealUpdate:
        for field_name in ("title", "product_line", "seat_count", "value_inr", "stage"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


class TaskCreate(BaseModel):
    contact_id: int | None = Field(default=None, ge=1)
    deal_id: int | None = Field(default=None, ge=1)
    title: str = Field(min_length=2, max_length=240)
    task_type: TASK_TYPE_VALUES = "call"
    due_at: datetime | None = None
    priority: TASK_PRIORITY_VALUES = "medium"
    status: TASK_STATUS_VALUES = "open"
    assigned_to: str | None = Field(default=None, max_length=160)

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Task title must be at least 2 characters")
        return cleaned


class TaskUpdate(BaseModel):
    contact_id: int | None = Field(default=None, ge=1)
    deal_id: int | None = Field(default=None, ge=1)
    title: str | None = Field(default=None, min_length=2, max_length=240)
    task_type: TASK_TYPE_VALUES | None = None
    due_at: datetime | None = None
    priority: TASK_PRIORITY_VALUES | None = None
    status: TASK_STATUS_VALUES | None = None
    assigned_to: str | None = Field(default=None, max_length=160)

    @field_validator("title")
    @classmethod
    def clean_optional_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Task title must be at least 2 characters")
        return cleaned

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> TaskUpdate:
        for field_name in ("title", "task_type", "priority", "status"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


class ContactImport(BaseModel):
    rows: list[ContactInput] = Field(min_length=1, max_length=10_000)


class NotificationSettings(BaseModel):
    reminder_enabled: bool
    reminder_minutes_before: int = Field(ge=15, le=1440)
    reminder_template: str = Field(min_length=1, max_length=4096)
    reminder_meta_template: str = Field(default="", max_length=512)
    reminder_meta_language: str = Field(default="en_US", max_length=20)
    reminder_meta_parameters: list[Literal["name", "date", "time", "minutes", "days"]] = Field(
        default_factory=lambda: ["name"], max_length=20
    )
    followup_enabled: bool
    followup_days: list[int] = Field(min_length=1, max_length=10)
    followup_template: str = Field(min_length=1, max_length=4096)
    followup_meta_template: str = Field(default="", max_length=512)
    followup_meta_language: str = Field(default="en_US", max_length=20)
    followup_meta_parameters: list[Literal["name", "date", "time", "minutes", "days"]] = Field(
        default_factory=lambda: ["name"], max_length=20
    )

    @field_validator("followup_days")
    @classmethod
    def valid_days(cls, values: list[int]) -> list[int]:
        if any(value < 1 or value > 90 for value in values):
            raise ValueError("Follow-up days must be between 1 and 90")
        return sorted(set(values))

    @field_validator("reminder_template", "followup_template")
    @classmethod
    def valid_message_placeholders(cls, value: str) -> str:
        try:
            parts = list(string.Formatter().parse(value))
        except ValueError as exc:
            raise ValueError("Use matching braces around placeholders") from exc
        allowed = {"name", "date", "time", "minutes", "days"}
        if any(
            field is not None and (field not in allowed or spec or conversion)
            for _, field, spec, conversion in parts
        ):
            raise ValueError("Use only the listed message placeholders")
        return value


class BillingRatesUpdate(BaseModel):
    marketing: float = Field(ge=0, le=1000)
    utility: float = Field(ge=0, le=1000)
    authentication: float = Field(ge=0, le=1000)
    service: float = Field(ge=0, le=1000)


class BillingSettingsUpdate(BaseModel):
    currency: Literal["INR", "USD", "EUR"] = "INR"
    low_balance_threshold: float = Field(default=500.0, ge=0, le=10_000_000)
    poll_interval_hours: int = Field(default=6, ge=1, le=24)
    rates: BillingRatesUpdate | None = None


class BillingRechargeCreate(BaseModel):
    amount: float = Field(ge=0, le=10_000_000)
    entry_type: Literal["recharge", "balance_set"] = "recharge"
    note: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def valid_amount_for_type(self) -> BillingRechargeCreate:
        if self.entry_type == "recharge" and self.amount <= 0:
            raise ValueError("Recharge amount must be greater than zero")
        return self


class RateLimitSettingsUpdate(BaseModel):
    auto_sync_portfolio_tier: bool = True
    portfolio_tier_safety_pct: int = Field(default=90, ge=50, le=100)
    manual_24h_recipient_cap: int = Field(default=0, ge=0, le=1_000_000)
    sender_gap_seconds: float = Field(default=1.0, ge=0.05, le=30.0)
    pair_gap_seconds: float = Field(default=META_MIN_PAIR_GAP_SECONDS, ge=META_MIN_PAIR_GAP_SECONDS, le=60.0)
    campaign_delay_seconds: float = Field(default=10.0, ge=META_MIN_PAIR_GAP_SECONDS, le=60.0)
    max_messages_per_minute: int = Field(default=30, ge=1, le=4800)
    marketing_cap_cooldown_hours: int = Field(default=24, ge=24, le=72)
    enforce_cap_on_all_templates: bool = True


class DMFlowSimulateRequest(BaseModel):
    graph: FlowGraph
    trigger_type: Literal["campaign", "keyword", "first_inbound", "manual"] = "campaign"
    replies: list[str] = Field(default_factory=list, max_length=30)
    variables: dict[str, Any] = Field(default_factory=dict)


class EmbeddedSignupCompleteRequest(BaseModel):
    code: str = Field(min_length=4, max_length=4096)
    waba_id: str = Field(min_length=5, max_length=64, pattern=r"^\d+$")
    phone_number_id: str = Field(min_length=5, max_length=64, pattern=r"^\d+$")
    business_id: str | None = Field(default=None, max_length=64)
    finish_event: str | None = Field(default=None, max_length=120)
    is_on_biz_app: bool | None = None

    @field_validator("business_id", mode="before")
    @classmethod
    def clean_business_id(cls, value: Any) -> str | None:
        if value is None or str(value).strip() == "":
            return None
        cleaned = str(value).strip()
        if not cleaned.isdigit():
            raise ValueError("business_id must contain digits only")
        return cleaned


class CoexistenceSyncRequest(BaseModel):
    sync_type: Literal["smb_app_state_sync", "history", "both"] = "both"


class AutomationSettingsUpdate(BaseModel):
    legacy_cam_bot_enabled: bool = False
    coexistence_auto_takeover: bool = True
    auto_reply_shield_enabled: bool = True
    instant_reply_threshold_seconds: int = Field(default=3, ge=0, le=30)
    max_auto_replies_per_contact_per_hour: int = Field(default=6, ge=1, le=50)
    custom_auto_reply_phrases: list[str] = Field(default_factory=list, max_length=100)
    default_reopen_template_id: int | None = Field(default=None, ge=1)
    default_reopen_template_parameters: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("custom_auto_reply_phrases")
    @classmethod
    def normalize_phrases(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            item = str(raw or "").strip()[:160]
            key = item.casefold()
            if item and key not in seen:
                seen.add(key)
                cleaned.append(item)
        return cleaned


class ManualFlowTriggerRequest(BaseModel):
    flow_id: int = Field(ge=1)


def _slot(day: date, start: time, duration: int) -> tuple[datetime, datetime]:
    now = datetime.now(IST)
    if day > now.date() + timedelta(days=BOOKING_HORIZON_DAYS):
        raise HTTPException(status_code=422, detail="Choose a date within the next 60 days")
    if start.minute % BOOKING_STEP_MINUTES or start.second or start.microsecond:
        raise HTTPException(status_code=422, detail="Choose a time shown in the booking form")
    begins = datetime.combine(day, start, tzinfo=IST)
    ends = begins + timedelta(minutes=duration)
    if day.weekday() == 6 or begins.time() < BUSINESS_START or ends.time() > BUSINESS_END:
        raise HTTPException(status_code=422, detail="Choose Monday-Saturday, 9:00 AM-6:30 PM IST")
    if begins <= now:
        raise HTTPException(status_code=422, detail="Choose a future meeting time")
    return begins, ends


def build_router(
    settings: Settings,
    repository: CRMRepository,
    waba: WABAClient,
    *,
    billing_scheduler: BillingSyncScheduler | None = None,
    pacing: SendPacing | None = None,
    dm_flow_engine: Any | None = None,
) -> APIRouter:
    router = APIRouter()
    current_user = current_user_dependency(settings, repository)
    login_limiter = LoginRateLimiter()
    login_account_limiter = LoginRateLimiter(max_failures=10, window_seconds=60)
    booking_ip_limiter = LoginRateLimiter(max_failures=10, window_seconds=600)
    booking_phone_limiter = LoginRateLimiter(max_failures=4, window_seconds=600)
    template_sync_limiter = LoginRateLimiter(max_failures=6, window_seconds=60)
    template_submit_limiter = LoginRateLimiter(max_failures=10, window_seconds=60)
    campaign_create_limiter = LoginRateLimiter(max_failures=20, window_seconds=60)

    async def admin_user(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if str(user.get("role", "")).lower() != "admin":
            raise HTTPException(status_code=403, detail="Administrator access required")
        return user

    @router.post("/api/auth/login")
    async def login(payload: LoginRequest, request: Request) -> dict[str, Any]:
        client_key = request.client.host if request.client else "unknown"
        account_key = payload.username.strip().lower()[:80] or "unknown"
        retry_after = await login_limiter.acquire(client_key)
        account_retry = await login_account_limiter.acquire(account_key)
        if retry_after is not None or account_retry is not None:
            wait = max(retry_after or 0, account_retry or 0)
            raise HTTPException(
                status_code=429,
                detail="Too many login attempts. Try again shortly.",
                headers={"Retry-After": str(wait)},
            )
        user = await repository.get_user_by_username(payload.username.strip())
        if user is None or not verify_password(payload.password, str(user["password_hash"])):
            raise HTTPException(status_code=401, detail="Invalid username or password")
        if not user["is_active"]:
            raise HTTPException(status_code=403, detail="Account disabled")
        await login_limiter.clear(client_key)
        await login_account_limiter.clear(account_key)
        token_version = int(user.get("token_version", 1) or 1)
        return {
            "access_token": create_access_token(
                int(user["id"]), str(user["role"]), settings, token_version=token_version
            ),
            "token_type": "bearer",
            "user": {key: user[key] for key in ("id", "username", "full_name", "role")},
        }

    @router.get("/api/auth/me")
    async def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return {key: user[key] for key in ("id", "username", "full_name", "role")}

    @router.post("/api/auth/change-password")
    async def change_password(
        payload: PasswordChange, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, str]:
        if not verify_password(payload.current_password, str(user["password_hash"])):
            raise HTTPException(status_code=400, detail="Current password is incorrect")
        changed = await repository.update_user_password(
            int(user["id"]), hash_password(payload.new_password)
        )
        if not changed:
            raise HTTPException(status_code=404, detail="Account not found")
        new_version = (
            changed
            if isinstance(changed, int) and not isinstance(changed, bool)
            else int(user.get("token_version", 1) or 1) + 1
        )
        return {
            "message": "Password changed successfully",
            "access_token": create_access_token(
                int(user["id"]), str(user["role"]), settings, token_version=new_version
            ),
            "token_type": "bearer",
        }

    @router.get("/api/public/config")
    async def public_config() -> dict[str, Any]:
        return {
            "company": "Mechman Solutions",
            "address": "256/50, Makarpura GIDC, Vadodara, Gujarat - 390010",
            "timezone": "Asia/Kolkata",
            "business_hours": "Monday-Saturday, 9:00 AM-6:30 PM IST",
            "duration_minutes": settings.meeting_duration_minutes,
            "booking_horizon_days": BOOKING_HORIZON_DAYS,
        }

    @router.get("/api/public/slots")
    async def available_slots(day: Annotated[date, Query(alias="date")]) -> list[dict[str, str]]:
        now = datetime.now(IST)
        if day.weekday() == 6 or not now.date() <= day <= now.date() + timedelta(days=BOOKING_HORIZON_DAYS):
            return []
        day_start = datetime.combine(day, BUSINESS_START, tzinfo=IST)
        day_end = datetime.combine(day, BUSINESS_END, tzinfo=IST)
        busy = await repository.busy_ranges(day_start, day_end)
        cursor = day_start
        slots = []
        while cursor + timedelta(minutes=settings.meeting_duration_minutes) <= day_end:
            end = cursor + timedelta(minutes=settings.meeting_duration_minutes)
            occupied = any(cursor < row["end_at"] and row["start_at"] < end for row in busy)
            if cursor > now and not occupied:
                slots.append(
                    {
                        "start_time": cursor.strftime("%H:%M"),
                        "end_time": end.strftime("%H:%M"),
                        "label": cursor.strftime("%-I:%M %p"),
                    }
                )
            cursor += timedelta(minutes=BOOKING_STEP_MINUTES)
        return slots

    @router.post("/api/public/meetings", status_code=status.HTTP_201_CREATED)
    async def create_public_meeting(
        payload: PublicMeetingCreate, request: Request
    ) -> dict[str, Any]:
        client_key = request.client.host if request.client else "unknown"
        ip_wait = await booking_ip_limiter.acquire(client_key)
        phone_wait = await booking_phone_limiter.acquire(payload.phone)
        if ip_wait is not None or phone_wait is not None:
            wait = max(ip_wait or 0, phone_wait or 0)
            raise HTTPException(
                status_code=429,
                detail="Too many booking requests. Please try again later.",
                headers={"Retry-After": str(wait)},
            )
        begins, ends = _slot(
            payload.meeting_date, payload.start_time, settings.meeting_duration_minutes
        )
        try:
            meeting = await repository.create_meeting(
                {
                    "name": payload.name,
                    "phone": payload.phone,
                    "email": payload.email,
                    "company": payload.company.strip(),
                    "city": payload.city.strip(),
                    "interest": payload.interest,
                    "purpose": payload.purpose,
                    "meeting_mode": "WhatsApp or phone call",
                    "start_at": begins,
                    "end_at": ends,
                    "source": "web_form",
                }
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "meeting_id": meeting["id"],
            "status": meeting["status"],
            "start_at": begins,
            "end_at": ends,
            "message": "Your meeting request is recorded. The Mechman team will confirm it shortly.",
        }

    @router.get("/api/dashboard/analytics")
    async def analytics(_: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        data = await repository.analytics()
        if hasattr(repository, "billing_summary"):
            data["billing"] = await repository.billing_summary(settings)
        if hasattr(repository, "get_active_waba_connection"):
            active_conn = await repository.get_active_waba_connection()
            if active_conn:
                data["coexistence"] = {
                    "connected": active_conn.get("status") in {"connected", "reconnected"},
                    "connection_mode": active_conn.get("connection_mode"),
                    "status": active_conn.get("status"),
                    "display_phone_number": active_conn.get("display_phone_number"),
                    "keepalive_days_idle": active_conn.get("keepalive_days_idle"),
                    "keepalive_warning": bool(active_conn.get("keepalive_warning")),
                    "last_echo_at": active_conn.get("last_echo_at"),
                    "history_sync_status": active_conn.get("history_sync_status"),
                    "contacts_sync_status": active_conn.get("contacts_sync_status"),
                }
            else:
                data["coexistence"] = None
        if hasattr(repository, "pipeline_analytics"):
            pipeline = await repository.pipeline_analytics()
            if isinstance(pipeline, dict):
                data["pipeline"] = pipeline
        return data

    @router.get("/api/meetings")
    async def meetings(
        _: dict[str, Any] = Depends(current_user),
        q: str = "",
        meeting_status: Annotated[str, Query(alias="status")] = "",
        date_from: str = "",
        date_to: str = "",
    ) -> list[dict[str, Any]]:
        try:
            return await repository.list_meetings(q, meeting_status, date_from, date_to)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/api/meetings", status_code=status.HTTP_201_CREATED)
    async def create_admin_meeting(
        payload: AdminMeetingCreate, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            meeting = await repository.create_meeting(
                {**payload.model_dump(), "source": "admin"}, str(user["username"])
            )
            return await repository.get_meeting(meeting["id"]) or meeting
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/api/meetings/{meeting_id}")
    async def meeting_detail(
        meeting_id: int, _: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        result = await repository.get_meeting(meeting_id)
        if not result:
            raise HTTPException(status_code=404, detail="Meeting not found")
        return result

    @router.patch("/api/meetings/{meeting_id}")
    async def update_meeting(
        meeting_id: int,
        payload: MeetingUpdate,
        user: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.update_meeting(
                meeting_id, payload.model_dump(exclude_none=True), str(user["username"])
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="Meeting not found")
        return result

    @router.get("/api/crm/contacts")
    async def contacts(
        _: dict[str, Any] = Depends(current_user),
        q: str = "",
        page: int | None = Query(default=None, ge=1),
        page_size: int = Query(default=50, ge=1, le=100),
        consent_status: Literal["opted_in"] | None = None,
    ) -> Any:
        return await repository.list_contacts(q, page, page_size, consent_status)

    @router.post("/api/crm/contacts", status_code=status.HTTP_201_CREATED)
    async def create_contact(
        payload: ContactInput, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            return await repository.save_contact(payload.model_dump()) or {}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/crm/contacts/import")
    async def import_contacts(
        payload: ContactImport, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, int]:
        try:
            return await repository.import_contacts([row.model_dump() for row in payload.rows])
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.put("/api/crm/contacts/{contact_id}")
    async def update_contact(
        contact_id: int, payload: ContactInput, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        values = payload.model_dump()
        for optional_field in ("assigned_to", "notes"):
            if optional_field not in payload.model_fields_set:
                values.pop(optional_field, None)
        try:
            result = await repository.save_contact(values, contact_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="Contact not found")
        return result

    @router.get("/api/crm/contacts/{contact_id}")
    async def contact_detail(
        contact_id: int, _: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        result = await repository.get_contact(contact_id)
        if not result:
            raise HTTPException(status_code=404, detail="Contact not found")
        return result

    @router.get("/api/deals")
    async def list_deals(
        _: dict[str, Any] = Depends(current_user),
        q: str = Query(default="", max_length=120),
        stage: str = Query(default="", max_length=40),
        owner: str = Query(default="", max_length=160),
        product_line: str = Query(default="", max_length=80),
    ) -> dict[str, Any]:
        return await repository.list_deals(
            q=q, stage=stage, owner=owner, product_line=product_line
        )

    @router.post("/api/deals", status_code=status.HTTP_201_CREATED)
    async def create_deal(
        payload: DealCreate, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            return await repository.create_deal(payload.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.patch("/api/deals/{deal_id}")
    async def update_deal(
        deal_id: int,
        payload: DealUpdate,
        _: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.update_deal(
                deal_id, payload.model_dump(exclude_unset=True)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="Deal not found")
        return result

    @router.delete(
        "/api/deals/{deal_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_model=None,
    )
    async def delete_deal(deal_id: int, _: dict[str, Any] = Depends(admin_user)) -> None:
        if not await repository.delete_deal(deal_id):
            raise HTTPException(status_code=404, detail="Deal not found")

    @router.get("/api/tasks")
    async def list_tasks(
        _: dict[str, Any] = Depends(current_user),
        task_status: Annotated[str, Query(alias="status", max_length=20)] = "",
        contact_id: int | None = Query(default=None, ge=1),
        deal_id: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        return await repository.list_tasks(
            status=task_status, contact_id=contact_id, deal_id=deal_id, limit=limit
        )

    @router.post("/api/tasks", status_code=status.HTTP_201_CREATED)
    async def create_task(
        payload: TaskCreate, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            return await repository.create_task(payload.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.patch("/api/tasks/{task_id}")
    async def update_task(
        task_id: int,
        payload: TaskUpdate,
        _: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.update_task(
                task_id, payload.model_dump(exclude_unset=True)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="Task not found")
        return result

    @router.delete(
        "/api/tasks/{task_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_model=None,
    )
    async def delete_task(task_id: int, _: dict[str, Any] = Depends(admin_user)) -> None:
        if not await repository.delete_task(task_id):
            raise HTTPException(status_code=404, detail="Task not found")

    @router.get("/api/search")
    async def global_search(
        _: dict[str, Any] = Depends(current_user),
        q: str = Query(default="", max_length=120),
        limit: int = Query(default=6, ge=1, le=25),
    ) -> dict[str, list[dict[str, Any]]]:
        return await repository.global_search(q=q, limit=limit)

    @router.put("/api/crm/contact-consent/{contact_id}")
    async def update_contact_consent(
        contact_id: int,
        payload: ContactConsentUpdate,
        user: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            saved = await repository.set_contact_consent(
                contact_id,
                payload.status,
                payload.source,
                payload.captured_at,
                {"updated_by": user["username"], "method": "crm"},
                expected_phone=payload.expected_phone,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not saved:
            raise HTTPException(status_code=404, detail="Contact not found")
        return (await repository.get_contact(contact_id)) or {}

    @router.get("/api/audiences")
    async def audiences(_: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
        return await repository.list_recipient_lists()

    @router.post("/api/audiences", status_code=status.HTTP_201_CREATED)
    async def create_audience(
        payload: RecipientListDraft, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        if not await repository.members_have_consent(payload.member_ids):
            raise HTTPException(
                status_code=422, detail="Choose contacts who opted in to WhatsApp messages"
            )
        try:
            return await repository.create_recipient_list(payload.model_dump())
        except Exception as exc:
            if "unique" in str(exc).lower():
                raise HTTPException(status_code=409, detail="Audience name already exists") from exc
            raise

    @router.put("/api/audiences/{list_id}")
    async def update_audience(
        list_id: int,
        payload: RecipientListDraft,
        _: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        if not await repository.members_have_consent(payload.member_ids, list_id):
            raise HTTPException(
                status_code=422, detail="Choose contacts who opted in to WhatsApp messages"
            )
        result = await repository.update_recipient_list(list_id, payload.model_dump())
        if not result:
            raise HTTPException(status_code=404, detail="Audience not found")
        return result

    @router.delete(
        "/api/audiences/{list_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_model=None,
    )
    async def delete_audience(list_id: int, _: dict[str, Any] = Depends(admin_user)) -> None:
        if not await repository.delete_recipient_list(list_id):
            raise HTTPException(status_code=404, detail="Audience not found")

    @router.get("/api/conversations")
    async def conversations(
        _: dict[str, Any] = Depends(current_user), q: str = Query(default="", max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> list[dict[str, Any]]:
        return await repository.list_conversations(q, limit=limit, offset=offset)

    @router.get("/api/conversations/{conversation_id}")
    async def conversation_detail(
        conversation_id: int,
        _: dict[str, Any] = Depends(current_user),
        message_offset: int = Query(default=0, ge=0),
        before_id: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        result = await repository.get_conversation(conversation_id)
        if not result:
            raise HTTPException(status_code=404, detail="Conversation not found")
        messages = await repository.list_messages(
            conversation_id, limit=101, offset=0 if before_id else message_offset, before_id=before_id
        )
        result["has_more_messages"] = len(messages) > 100
        result["messages"] = messages[-100:]
        if hasattr(repository, "get_service_window_status"):
            win = await repository.get_service_window_status(conversation_id)
            result["service_window_open"] = bool(win.get("open"))
            expires_at = win.get("expires_at")
            result["service_window_expires_at"] = (
                expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at
            )
            result["service_window_remaining_seconds"] = int(win.get("remaining_seconds") or 0)
        else:
            result["service_window_open"] = await repository.within_service_window(conversation_id)
            result["service_window_expires_at"] = None
            result["service_window_remaining_seconds"] = 0
        conn_info = (
            await waba.active_connection_info()
            if hasattr(waba, "active_connection_info")
            else {"connection_mode": "cloud_api_only"}
        )
        result["connection_mode"] = conn_info.get("connection_mode", "cloud_api_only")
        if hasattr(repository, "get_automation_settings"):
            auto_cfg = await repository.get_automation_settings(settings)
            result["default_reopen_template_id"] = auto_cfg.get("default_reopen_template_id")
            result["default_reopen_template_parameters"] = auto_cfg.get(
                "default_reopen_template_parameters", []
            )
        if result.get("contact_id") and hasattr(repository, "contact_context_bundle"):
            bundle = await repository.contact_context_bundle(int(result["contact_id"]))
            if isinstance(bundle, dict):
                result["deals"] = bundle.get("deals", [])
                result["tasks"] = bundle.get("tasks", [])
                result["meetings"] = bundle.get("meetings", [])
        return result

    @router.post("/api/conversations/{conversation_id}/trigger-flow")
    async def trigger_dm_flow_for_conversation(
        conversation_id: int,
        payload: ManualFlowTriggerRequest,
        user: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        if dm_flow_engine is None or not hasattr(dm_flow_engine, "start_manual_flow"):
            raise HTTPException(status_code=503, detail="DM flow engine is unavailable")
        try:
            execution = await dm_flow_engine.start_manual_flow(
                payload.flow_id, conversation_id, actor=str(user["username"])
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except WABAError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return execution

    @router.post("/api/conversations/{conversation_id}/take-over")
    async def take_over(
        conversation_id: int, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        result = await repository.set_takeover(conversation_id, True)
        if not result:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return result

    @router.post("/api/conversations/{conversation_id}/return-to-bot")
    async def return_to_bot(
        conversation_id: int, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        result = await repository.set_takeover(conversation_id, False)
        if not result:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return result

    @router.post("/api/conversations/{conversation_id}/messages")
    async def send_manual_message(
        conversation_id: int,
        payload: ManualMessage,
        _: dict[str, Any] = Depends(admin_user),
        send_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=16, max_length=128),
    ) -> dict[str, Any]:
        conversation = await repository.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(status_code=404, detail="Conversation not found")
        request_hash = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()

        def send_receipt(previous: dict[str, Any]) -> dict[str, Any]:
            if previous["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="This send key was used for a different reply")
            if previous["status"] == "accepted":
                return {"wa_message_id": previous["wa_message_id"]}
            raise HTTPException(
                status_code=409,
                detail="This reply may already be sending or sent. Refresh the conversation and verify before sending again.",
            )

        if send_key:
            previous = await repository.get_manual_message_send(conversation_id, send_key)
            if previous and (previous["status"] != "failed" or previous["request_hash"] != request_hash):
                return send_receipt(previous)
        if not conversation["is_taken_over"]:
            raise HTTPException(
                status_code=409, detail="Take over this conversation before replying"
            )
        if payload.template_id:
            template = await repository.get_template(payload.template_id)
            if not template or template["status"] != "APPROVED":
                raise HTTPException(status_code=422, detail="Choose an approved Meta template")
            if template.get("category") == "MARKETING" and not await repository.contact_opted_in(
                conversation["contact_id"], conversation["phone"]
            ):
                raise HTTPException(
                    status_code=409, detail="This contact has not opted in to campaign messages"
                )
            expected_parameters = max(
                [int(value) for value in re.findall(r"\{\{(\d+)\}\}", template["body"])],
                default=0,
            )
            if len(payload.parameters) != expected_parameters:
                raise HTTPException(
                    status_code=422,
                    detail=f"This template requires {expected_parameters} parameter value(s)",
                )
            body = template["body"]
            for index, value in enumerate(payload.parameters, 1):
                body = body.replace(f"{{{{{index}}}}}", value)
            message_type = "template"
        elif payload.text:
            if not await repository.within_service_window(conversation_id):
                raise HTTPException(
                    status_code=409,
                    detail="The 24-hour service window is closed. Send an approved Meta template instead.",
                )
            body = payload.text
            message_type = "text"
        else:
            raise HTTPException(status_code=422, detail="Message text or template is required")
        if send_key and not await repository.claim_manual_message_send(conversation_id, send_key, request_hash):
            previous = await repository.get_manual_message_send(conversation_id, send_key)
            if previous:
                return send_receipt(previous)
            raise HTTPException(status_code=409, detail="This reply could not be claimed")
        try:
            if message_type == "template":
                parameters = (conversation["phone"], template["name"], template["language"], payload.parameters)
                template_cat = str(template.get("category") or "UTILITY")
                if template_cat.upper() == "MARKETING":
                    async def check_consent() -> bool:
                        return await repository.contact_opted_in(conversation["contact_id"], conversation["phone"])

                    wa_id = await waba.send_template(
                        *parameters,
                        before_send=check_consent,
                        template_category=template_cat,
                        business_initiated=True,
                    )
                    if wa_id is None:
                        if send_key:
                            await repository.finish_manual_message_send(conversation_id, send_key, "failed")
                        raise HTTPException(status_code=409, detail="This contact has not opted in to campaign messages")
                else:
                    wa_id = await waba.send_template(
                        *parameters,
                        template_category=template_cat,
                        business_initiated=True,
                    )
            else:
                wa_id = await waba.send_text(conversation["phone"], body)
            if not wa_id:
                raise WABAError("Meta returned no message ID", outcome_unknown=True)
            message = await repository.add_message(
                conversation_id,
                direction="outbound",
                body=body,
                sender="admin",
                wa_message_id=wa_id,
                message_type=message_type,
                status="accepted",
                manual_send_key=send_key,
            )
            if hasattr(repository, "record_outbound_billing_event"):
                await repository.record_outbound_billing_event(
                    wa_id,
                    source="manual",
                    category=str(template.get("category") or "utility")
                    if message_type == "template"
                    else "service",
                    billable=None if message_type == "template" else False,
                    status="accepted",
                )
        except WABAError as exc:
            if send_key:
                await repository.finish_manual_message_send(
                    conversation_id, send_key, "uncertain" if exc.outcome_unknown else "failed"
                )
            if exc.outcome_unknown:
                raise HTTPException(status_code=502, detail="Send outcome is unknown. Verify the reply before sending again.") from exc
            if exc.is_throttle or exc.pacing_active or exc.code == 131056:
                headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
                raise HTTPException(status_code=429, detail="WhatsApp is rate-limited. Try again after the cooldown.", headers=headers) from exc
            raise HTTPException(status_code=502, detail="Meta rejected the WhatsApp reply.") from exc
        except HTTPException:
            raise
        except (Exception, asyncio.CancelledError):
            if send_key:
                await asyncio.shield(repository.finish_manual_message_send(conversation_id, send_key, "uncertain"))
            raise
        return message or {"wa_message_id": wa_id}

    @router.get("/api/templates")
    async def templates(
        _: dict[str, Any] = Depends(current_user),
    ) -> list[dict[str, Any]]:
        return await repository.list_templates()

    @router.post("/api/templates", status_code=status.HTTP_201_CREATED)
    async def create_template(
        payload: TemplateDraft, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            return await repository.create_template({**payload.model_dump(), "status": "DRAFT"})
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.put("/api/templates/{template_id}")
    async def update_template(
        template_id: int,
        payload: TemplateDraft,
        _: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.update_template_draft(
                template_id,
                {**payload.model_dump(), "status": "DRAFT", "rejection_reason": None},
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="Template not found")
        return result or {}

    @router.post("/api/templates/{template_id}/submit")
    async def submit_template(
        template_id: int, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        retry_after = await template_submit_limiter.acquire(str(user["id"]))
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Too many Meta template submissions. Wait briefly to avoid WABA rate limit (80007).",
                headers={"Retry-After": str(retry_after)},
            )
        template = await repository.begin_template_submission(template_id)
        if not template:
            raise HTTPException(status_code=404, detail="Template not found")
        if template.get("submission_conflict"):
            raise HTTPException(
                status_code=409,
                detail="Template is already submitted or awaiting a Meta status sync",
            )
        try:
            meta = await waba.submit_template(template)
        except WABAError as exc:
            unknown = exc.outcome_unknown or bool(exc.http_status and exc.http_status >= 500)
            await repository.finish_template_submission(
                template_id,
                {
                    "status": "SUBMISSION_UNKNOWN" if unknown else "SUBMISSION_FAILED",
                    "rejection_reason": (
                        "Meta did not confirm the submission. Check its status before trying again."
                        if unknown
                        else str(exc)[:2000]
                    ),
                },
            )
            raise HTTPException(
                status_code=502,
                detail=(
                    "Meta did not confirm the submission. Check its status before trying again."
                    if unknown
                    else str(exc)
                ),
            ) from exc
        result = await repository.finish_template_submission(
            template_id,
            {
                "status": "PENDING",
                "meta_template_id": str(meta.get("id", "")),
                "rejection_reason": None,
            },
        )
        return result or {}

    @router.post("/api/templates/{template_id}/recover-submission")
    async def recover_template_submission(
        template_id: int, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        template = await repository.get_template(template_id)
        if not template:
            raise HTTPException(status_code=404, detail="Template not found")
        if template["status"] not in {"SUBMITTING", "SUBMISSION_UNKNOWN"}:
            raise HTTPException(status_code=409, detail="This template does not need recovery")
        try:
            remote = await waba.find_meta_template(template["name"], template["language"])
        except WABAError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        values = (
            {
                "status": str(remote.get("status", "PENDING")),
                "meta_template_id": str(remote.get("id", "")),
                "rejection_reason": remote.get("rejected_reason"),
                "synced_at": datetime.now(IST),
            }
            if remote
            else {
                "status": "SUBMISSION_FAILED",
                "rejection_reason": "Meta has no matching template. Review the draft and submit again.",
                "synced_at": datetime.now(IST),
            }
        )
        return (
            await repository.recover_template_submission(
                template_id, str(template["status"]), values
            )
        ) or {}

    @router.post("/api/templates/sync")
    async def sync_templates(user: dict[str, Any] = Depends(admin_user)) -> dict[str, int]:
        retry_after = await template_sync_limiter.acquire(str(user["id"]))
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Meta template sync is rate-limited to protect your WABA Graph API quota (80007).",
                headers={"Retry-After": str(retry_after)},
            )
        sync_started_at = datetime.now(IST)
        try:
            remote = await waba.list_meta_templates()
        except WABAError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        for item in remote:
            components = {
                str(component.get("type", "")).upper(): component
                for component in item.get("components", [])
            }
            body_component = components.get("BODY", {})
            body_examples = body_component.get("example", {}).get("body_text", [[]])
            variable_examples = body_examples[0] if body_examples else []
            await repository.update_template_from_meta(
                str(item.get("name", "")),
                str(item.get("language", "")),
                {
                    "status": str(item.get("status", "PENDING")),
                    "meta_template_id": str(item.get("id", "")),
                    "category": str(item.get("category", "UTILITY")),
                    "header": components.get("HEADER", {}).get("text"),
                    "header_format": str(components.get("HEADER", {}).get("format", "NONE")),
                    "body": str(body_component.get("text", "Imported from Meta")),
                    "footer": components.get("FOOTER", {}).get("text"),
                    "buttons": components.get("BUTTONS", {}).get("buttons", []),
                    "variables": variable_examples,
                    "rejection_reason": item.get("rejected_reason"),
                    "synced_at": sync_started_at,
                },
            )
        return {"synced": len(remote)}

    @router.get("/api/dm-flows")
    async def dm_flows(
        published_only: bool = False,
        _: dict[str, Any] = Depends(current_user),
    ) -> list[dict[str, Any]]:
        return await repository.list_dm_flows(published_only)

    @router.post("/api/dm-flows", status_code=status.HTTP_201_CREATED)
    async def create_dm_flow(
        payload: DMFlowCreate, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        return await repository.create_dm_flow(
            payload.name,
            payload.description,
            payload.graph.model_dump(mode="json"),
            str(user["username"]),
            trigger_type=payload.trigger_type,
            trigger_config=payload.trigger_config,
            priority=payload.priority,
        )

    @router.post("/api/dm-flows/validate")
    async def validate_dm_flow(
        graph: FlowGraph, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        return {"valid": True, "graph": graph.model_dump(mode="json")}

    @router.post("/api/dm-flows/simulate")
    async def simulate_dm_flow(
        payload: DMFlowSimulateRequest, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            return simulate_flow(
                payload.graph.model_dump(mode="json"),
                payload.replies,
                payload.variables,
                trigger_type=payload.trigger_type,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/api/dm-flows/executions")
    async def dm_flow_executions(
        limit: int = Query(default=100, ge=1, le=500),
        _: dict[str, Any] = Depends(current_user),
    ) -> list[dict[str, Any]]:
        return await repository.list_dm_flow_executions(limit=limit)

    @router.get("/api/dm-flows/executions/{execution_id}")
    async def dm_flow_execution(
        execution_id: int, _: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        result = await repository.get_dm_flow_execution(execution_id)
        if not result:
            raise HTTPException(status_code=404, detail="DM flow execution not found")
        result["events"] = await repository.dm_flow_execution_events(execution_id)
        return result

    @router.post("/api/dm-flows/executions/{execution_id}/cancel")
    async def cancel_dm_flow_execution(
        execution_id: int, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            result = await repository.cancel_dm_flow_execution(execution_id, str(user["username"]))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="DM flow execution not found")
        result["events"] = await repository.dm_flow_execution_events(execution_id)
        return result

    @router.post("/api/dm-flows/executions/{execution_id}/resume")
    async def resume_dm_flow_execution(
        execution_id: int, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            result = await repository.resume_dm_flow_execution(execution_id, str(user["username"]))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="DM flow execution not found")
        result["events"] = await repository.dm_flow_execution_events(execution_id)
        return result

    @router.get("/api/dm-flows/{flow_id}")
    async def dm_flow_detail(
        flow_id: int, _: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        result = await repository.get_dm_flow(flow_id)
        if not result:
            raise HTTPException(status_code=404, detail="DM flow not found")
        result["executions"] = await repository.list_dm_flow_executions(flow_id, limit=100)
        return result

    @router.put("/api/dm-flows/{flow_id}")
    async def update_dm_flow(
        flow_id: int,
        payload: DMFlowUpdate,
        _: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.update_dm_flow(
                flow_id,
                payload.expected_version,
                payload.name,
                payload.description,
                payload.graph.model_dump(mode="json"),
                trigger_type=payload.trigger_type,
                trigger_config=payload.trigger_config,
                priority=payload.priority,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="DM flow not found")
        return result

    @router.post("/api/dm-flows/{flow_id}/publish")
    async def publish_dm_flow(
        flow_id: int,
        payload: DMFlowCommand,
        user: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.publish_dm_flow(
                flow_id, payload.expected_version, str(user["username"])
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="DM flow not found")
        return result

    @router.post("/api/dm-flows/{flow_id}/duplicate", status_code=status.HTTP_201_CREATED)
    async def duplicate_dm_flow(
        flow_id: int, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        result = await repository.duplicate_dm_flow(flow_id, str(user["username"]))
        if not result:
            raise HTTPException(status_code=404, detail="DM flow not found")
        return result

    @router.post("/api/dm-flows/{flow_id}/archive")
    async def archive_dm_flow(
        flow_id: int,
        payload: DMFlowCommand,
        _: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.archive_dm_flow(flow_id, payload.expected_version)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="DM flow not found")
        return result

    @router.post("/api/campaigns/import/preview")
    async def preview_campaign_import(
        upload: UploadFile = File(...), _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        content = await upload.read(8 * 1024 * 1024 + 1)
        if len(content) > 8 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Recipient file is limited to 8 MB")
        try:
            return await asyncio.to_thread(parse_recipient_file, upload.filename or "recipients.csv", content)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/api/campaigns/media", status_code=status.HTTP_201_CREATED)
    async def upload_campaign_media(
        upload: UploadFile = File(...), _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        mime_type = upload.content_type or "application/octet-stream"
        media_type = infer_media_type(mime_type)
        if not media_type:
            raise HTTPException(status_code=422, detail="Use an image, video, PDF, DOC, or DOCX")
        type_limit = {
            "IMAGE": 5 * 1024 * 1024,
            "VIDEO": 16 * 1024 * 1024,
            "DOCUMENT": settings.max_media_bytes,
        }[media_type]
        content = await _read_bounded_upload(upload, type_limit, str(media_type).title())
        if not content:
            raise HTTPException(status_code=422, detail="Uploaded media file is empty")
        if not _matches_magic_bytes(content, mime_type):
            raise HTTPException(
                status_code=422,
                detail="Uploaded file contents do not match the declared media type",
            )
        suffix = Path(upload.filename or "media").suffix.lower()[:10]
        if suffix and not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
            suffix = ""
        storage_name = f"{uuid.uuid4().hex}{suffix}"
        media_root = Path(settings.media_root)
        media_root.mkdir(parents=True, exist_ok=True)
        target_path = media_root / storage_name
        target_path.write_bytes(content)
        try:
            return await repository.save_media_asset(
                {
                    "original_name": Path(upload.filename or "media").name[:255],
                    "storage_name": storage_name,
                    "mime_type": mime_type,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
        except Exception:
            target_path.unlink(missing_ok=True)
            raise

    @router.post("/api/templates/media-sample", status_code=status.HTTP_201_CREATED)
    async def upload_template_media_sample(
        upload: UploadFile = File(...), _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, str]:
        mime_type = upload.content_type or "application/octet-stream"
        allowed_types = {
            "image/jpeg": "IMAGE",
            "image/png": "IMAGE",
            "video/mp4": "VIDEO",
            "application/pdf": "DOCUMENT",
        }
        media_type = allowed_types.get(mime_type)
        if media_type is None:
            raise HTTPException(status_code=422, detail="Use a JPG, PNG, MP4, or PDF sample")
        type_limit = {
            "IMAGE": 5 * 1024 * 1024,
            "VIDEO": 16 * 1024 * 1024,
            "DOCUMENT": settings.max_media_bytes,
        }[media_type]
        content = await _read_bounded_upload(upload, type_limit, media_type.title())
        if not content:
            raise HTTPException(status_code=422, detail="Sample file is empty")
        if not _matches_magic_bytes(content, mime_type):
            raise HTTPException(
                status_code=422,
                detail="Sample file contents do not match the declared media type",
            )
        try:
            handle = await waba.upload_template_header_sample(
                content, mime_type, upload.filename or "sample"
            )
        except WABAError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {
            "header_format": media_type,
            "header_sample_handle": handle,
            "original_name": Path(upload.filename or "sample").name[:255],
        }

    @router.get("/api/campaigns")
    async def campaigns(
        include_archived: bool = False,
        user: dict[str, Any] = Depends(current_user),
    ) -> list[dict[str, Any]]:
        if include_archived and str(user.get("role", "")).lower() != "admin":
            raise HTTPException(status_code=403, detail="Administrator access required")
        return await repository.list_campaigns(include_archived=include_archived)

    @router.get("/api/campaigns/{campaign_id}")
    async def campaign_detail(
        campaign_id: int, _: dict[str, Any] = Depends(current_user),
        summary: bool = False,
        run_id: int | None = Query(default=None, ge=1),
        delivery_limit: int | None = Query(default=None, ge=1, le=100),
        delivery_offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        result = await repository.get_campaign(
            campaign_id, summary=summary, run_id=run_id,
            delivery_limit=delivery_limit, delivery_offset=delivery_offset,
        )
        if not result:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return result

    @router.post("/api/campaigns", status_code=status.HTTP_201_CREATED)
    async def create_campaign(
        payload: CampaignCreate,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key", min_length=16, max_length=128)
        ],
        user: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        retry_after = await campaign_create_limiter.acquire(str(user["id"]))
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Too many campaigns scheduled in a short window. Try again shortly.",
                headers={"Retry-After": str(retry_after)},
            )
        template = await repository.get_template(payload.template_id)
        if not template or str(template.get("status", "")).upper() != "APPROVED":
            raise HTTPException(status_code=422, detail="Choose an approved Meta template")
        flow_version = None
        if payload.dm_flow_version_id:
            flow_version = await repository.get_dm_flow_version(payload.dm_flow_version_id)
            if not flow_version or flow_version.get("flow_archived"):
                raise HTTPException(status_code=422, detail="Choose an available published DM flow")
            quick_reply_buttons = [
                button
                for button in template.get("buttons") or []
                if str(button.get("type", "")).upper() == "QUICK_REPLY"
            ]
            entry_choices = campaign_entry_choices(flow_version["graph"])
            labels_match = all(
                normalize_reply(str(button.get("text") or button.get("title") or ""))
                == normalize_reply(str(choice.get("label") or ""))
                for button, choice in zip(quick_reply_buttons, entry_choices, strict=False)
            )
            if quick_reply_buttons and (
                len(quick_reply_buttons) != len(entry_choices) or not labels_match
            ):
                raise HTTPException(
                    status_code=422,
                    detail="The template quick replies must match the DM flow entry choice labels in the same order.",
                )
        required = max(
            [int(value) for value in re.findall(r"\{\{(\d+)\}\}", template["body"])],
            default=0,
        )
        if len(payload.parameter_mapping) != required:
            raise HTTPException(
                status_code=422,
                detail=f"Template requires {required} mapped variable(s)",
            )
        header_format = str(template.get("header_format") or "NONE").upper()
        if header_format in {"IMAGE", "VIDEO", "DOCUMENT"}:
            if not payload.asset_id:
                raise HTTPException(
                    status_code=422, detail=f"{header_format.title()} template requires media"
                )
            asset = await repository.get_media_asset(payload.asset_id)
            if not asset or infer_media_type(asset["mime_type"]) != header_format:
                raise HTTPException(
                    status_code=422, detail=f"Upload matching {header_format.lower()} media"
                )
        elif payload.asset_id:
            raise HTTPException(status_code=422, detail="Selected template does not accept media")

        if payload.source_type == "list":
            rows = await repository.resolve_recipient_list(int(payload.list_id or 0))
            recipients = [
                {
                    "contact_id": row["id"],
                    "phone": row["phone"],
                    "name": row["name"],
                    "variables": row,
                    "consent_source": row["consent_source"],
                    "consent_captured_at": row["consent_captured_at"],
                    "consent_evidence": row.get("consent_evidence") or {},
                }
                for row in rows
            ]
            if (
                payload.expected_recipient_count is not None
                and len(recipients) != payload.expected_recipient_count
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Audience changed. Review the recipient count and schedule again.",
                )
        else:
            recipients = [
                {
                    "phone": row.phone,
                    "name": row.name or row.variables.get("name"),
                    "variables": row.variables,
                    "consent_source": payload.consent_source,
                    "consent_captured_at": payload.consent_captured_at,
                    "consent_evidence": {
                        "method": f"{payload.source_type}_confirmation",
                        "confirmed_by": user["username"],
                        "reference": payload.consent_evidence,
                    },
                }
                for row in payload.recipients
            ]
        if not recipients:
            raise HTTPException(status_code=422, detail="Audience contains no opted-in recipients")
        for recipient in recipients:
            try:
                render_parameters(payload.parameter_mapping, recipient["variables"])
            except ValueError as exc:
                raise HTTPException(
                    status_code=422, detail=f"Recipient data is incomplete: {exc}"
                ) from exc
        scheduled_at = payload.scheduled_at
        if scheduled_at.tzinfo is None:
            scheduled_at = scheduled_at.replace(tzinfo=IST)
        if scheduled_at <= datetime.now(UTC):
            raise HTTPException(status_code=422, detail="Choose a future campaign time")
        rl_config = (
            await repository.get_rate_limit_settings()
            if hasattr(repository, "get_rate_limit_settings")
            else {}
        )
        effective_throttle = (
            effective_campaign_delay(rl_config, payload.throttle_seconds)
            if rl_config
            else max(CAMPAIGN_MIN_SEND_DELAY, payload.throttle_seconds)
        )
        try:
            request_hash = hashlib.sha256(
                json.dumps(payload.model_dump(mode="json"), sort_keys=True).encode()
            ).hexdigest()
            return await repository.create_campaign(
                {
                    "name": payload.name,
                    "template_id": payload.template_id,
                    "list_id": payload.list_id,
                    "asset_id": payload.asset_id,
                    "dm_flow_version_id": payload.dm_flow_version_id,
                    "source_type": payload.source_type,
                    "schedule_type": payload.schedule_type,
                    "scheduled_at": scheduled_at.astimezone(UTC),
                    "timezone": "Asia/Kolkata",
                    "status": "scheduled",
                    "parameter_mapping": payload.parameter_mapping,
                    "throttle_seconds": effective_throttle,
                    "created_by": str(user["username"]),
                    "idempotency_key": idempotency_key,
                    "request_hash": request_hash,
                },
                recipients,
            )
        except ValueError as exc:
            code = 409 if str(exc).startswith(("Audience changed.", "Idempotency key")) else 422
            raise HTTPException(status_code=code, detail=str(exc)) from exc

    @router.post("/api/campaigns/{campaign_id}/{action}")
    async def campaign_action(
        campaign_id: int,
        action: Literal["pause", "resume", "cancel"],
        user: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.set_campaign_status(
                campaign_id, action, str(user["username"])
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return result

    @router.post(
        "/api/campaigns/{campaign_id}/deliveries/retry-failed",
        status_code=status.HTTP_201_CREATED,
    )
    async def retry_failed_campaign(
        campaign_id: int, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            return await repository.retry_failed_campaign(campaign_id, str(user["username"]))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/api/campaigns/{campaign_id}")
    async def archive_campaign(
        campaign_id: int,
        confirm_name: str = Query(min_length=1, max_length=180),
        user: dict[str, Any] = Depends(admin_user),
    ) -> dict[str, Any]:
        try:
            result = await repository.archive_campaign(
                campaign_id, confirm_name, str(user["username"])
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not result:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return result

    @router.get("/api/settings/notifications")
    async def notification_settings(
        _: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        return await repository.notification_settings()

    @router.put("/api/settings/notifications")
    async def save_notification_settings(
        payload: NotificationSettings, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        templates = await repository.list_templates()
        for prefix in ("reminder", "followup"):
            name = getattr(payload, f"{prefix}_meta_template")
            if not name:
                continue
            language = getattr(payload, f"{prefix}_meta_language")
            template = next(
                (
                    item
                    for item in templates
                    if item["name"] == name
                    and item["language"] == language
                    and item["status"] == "APPROVED"
                ),
                None,
            )
            if not template or template.get("header_format") in {"IMAGE", "VIDEO", "DOCUMENT"}:
                raise HTTPException(
                    status_code=422, detail=f"Choose an approved text-only {prefix} template"
                )
            count = max(
                [int(value) for value in re.findall(r"\{\{(\d+)\}\}", template["body"])], default=0
            )
            if len(getattr(payload, f"{prefix}_meta_parameters")) != count:
                raise HTTPException(status_code=422, detail=f"Map all {prefix} template variables")
        return await repository.save_notification_settings(payload.model_dump())

    @router.get("/api/settings/notifications/deliveries")
    async def notification_deliveries(
        _: dict[str, Any] = Depends(current_user),
    ) -> list[dict[str, Any]]:
        return await repository.list_deliveries()

    @router.get("/api/settings/billing")
    async def billing_settings_summary(
        _: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        return await repository.billing_summary(settings)

    @router.put("/api/settings/billing")
    async def update_billing_settings(
        payload: BillingSettingsUpdate, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        await repository.save_billing_config(payload.model_dump())
        return await repository.billing_summary(settings)

    @router.post("/api/settings/billing/recharges", status_code=status.HTTP_201_CREATED)
    async def record_billing_recharge(
        payload: BillingRechargeCreate, user: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        config = await repository.get_billing_config()
        await repository.record_billing_recharge(
            amount=payload.amount,
            entry_type=payload.entry_type,
            note=payload.note,
            recorded_by=str(user["username"]),
            currency=str(config.get("currency") or "INR"),
        )
        return await repository.billing_summary(settings)

    @router.post("/api/settings/billing/sync")
    async def sync_meta_billing(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
        runner = billing_scheduler or BillingSyncScheduler(repository, waba, settings)
        return await runner.sync_now()

    @router.post("/api/settings/billing/reset-counter")
    async def reset_billing_counter(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
        await repository.reset_billing_counter()
        return await repository.billing_summary(settings)

    async def _rate_limits_payload() -> dict[str, Any]:
        config = await repository.get_rate_limit_settings()
        conn_info = (
            await waba.active_connection_info()
            if hasattr(waba, "active_connection_info")
            else {"connection_mode": "cloud_api_only"}
        )
        connection_mode = str(conn_info.get("connection_mode") or "cloud_api_only")
        cap, cap_source = effective_24h_recipient_cap(
            config, env_fallback_cap=settings.campaign_rolling_recipient_limit
        )
        throttle = (
            await repository.waba_throttle_status()
            if hasattr(repository, "waba_throttle_status")
            else {"active": False, "until": None, "reason": None, "backoff_level": 0}
        )
        live = (
            await pacing.status_snapshot()
            if pacing is not None
            else {"active_24h_recipients": 0, "active_pair_deferrals": 0, "active_marketing_caps": 0}
        )
        return {
            "config": config,
            "connection_mode": connection_mode,
            "effective_mps_cap": (
                META_COEXISTENCE_MPS if connection_mode == "coexistence" else META_DEFAULT_MPS
            ),
            "effective": {
                "recipient_24h_cap": cap,
                "recipient_24h_cap_source": cap_source,
                "sender_gap_seconds": round(
                    effective_sender_gap(config, connection_mode=connection_mode), 3
                ),
                "max_messages_per_minute": effective_max_messages_per_minute(
                    config, connection_mode=connection_mode
                ),
                "pair_gap_seconds": effective_pair_gap(config),
                "campaign_delay_seconds": effective_campaign_delay(config),
            },
            "live": live,
            "sender_cooldown": throttle,
            "meta_reference": {
                "default_mps": META_DEFAULT_MPS,
                "coexistence_mps": META_COEXISTENCE_MPS,
                "upgraded_mps": META_UPGRADED_MPS,
                "min_pair_gap_seconds": META_MIN_PAIR_GAP_SECONDS,
                "portfolio_tiers": META_PORTFOLIO_TIER_LIMITS,
            },
        }

    @router.get("/api/settings/rate-limits")
    async def get_rate_limits(_: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return await _rate_limits_payload()

    @router.put("/api/settings/rate-limits")
    async def update_rate_limits(
        payload: RateLimitSettingsUpdate, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        await repository.save_rate_limit_settings(payload.model_dump())
        if hasattr(waba, "invalidate_rate_limit_cache"):
            waba.invalidate_rate_limit_cache()
        return await _rate_limits_payload()

    @router.get("/api/settings/automation")
    async def get_automation_settings(
        _: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        return await repository.get_automation_settings(settings)

    @router.put("/api/settings/automation")
    async def update_automation_settings(
        payload: AutomationSettingsUpdate, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        if payload.default_reopen_template_id is not None:
            template = await repository.get_template(payload.default_reopen_template_id)
            if (
                not template
                or str(template.get("status", "")).upper() != "APPROVED"
                or template.get("header_format") in {"IMAGE", "VIDEO", "DOCUMENT"}
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Choose an approved text-only Meta template for 24h window re-opening",
                )
        return await repository.save_automation_settings(payload.model_dump())

    @router.get("/api/waba/embedded-signup/config")
    async def embedded_signup_config(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
        app_id = settings.meta_tech_provider_app_id or settings.meta_app_id
        config_id = settings.meta_embedded_signup_config_id
        return {
            "app_id": app_id,
            "config_id": config_id,
            "api_version": settings.meta_api_version,
            "configured": bool(app_id and config_id and settings.meta_app_secret),
        }

    @router.post("/api/waba/embedded-signup/complete")
    async def complete_embedded_signup(
        payload: EmbeddedSignupCompleteRequest, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        try:
            access_token = await waba.exchange_embedded_signup_code(payload.code)
        except WABAError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        finish_event = str(payload.finish_event or "").upper()
        is_coexistence = (
            payload.is_on_biz_app is True
            or finish_event == "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING"
            or (payload.is_on_biz_app is None and finish_event != "FINISH")
        )
        connection_mode = "coexistence" if is_coexistence else "cloud_api_only"
        connection = await repository.upsert_waba_connection(
            business_id=payload.business_id,
            waba_id=payload.waba_id,
            phone_number_id=payload.phone_number_id,
            access_token=access_token,
            encryption_key=settings.effective_encryption_key,
            connection_mode=connection_mode,
            metadata={"finish_event": finish_event or None},
        )
        if hasattr(waba, "invalidate_connection_cache"):
            waba.invalidate_connection_cache()

        subscribed = False
        subscribe_error: str | None = None
        try:
            await waba.subscribe_waba_app(payload.waba_id, access_token)
            subscribed = True
        except WABAError as exc:
            subscribe_error = str(exc)

        contacts_sync: dict[str, Any] = {"status": "skipped"}
        history_sync: dict[str, Any] = {"status": "skipped"}
        if connection_mode == "coexistence":
            for sync_type, field_name, bucket in (
                ("smb_app_state_sync", "contacts_sync_status", contacts_sync),
                ("history", "history_sync_status", history_sync),
            ):
                try:
                    await waba.trigger_coexistence_sync(
                        payload.phone_number_id, sync_type, access_token
                    )
                    bucket["status"] = "requested"
                    await repository.update_waba_connection_sync(
                        payload.waba_id, **{field_name: "requested"}
                    )
                except WABAError as exc:
                    state = "declined" if exc.code == 131000 else "failed"
                    bucket["status"] = state
                    bucket["error"] = str(exc)
                    await repository.update_waba_connection_sync(
                        payload.waba_id, **{field_name: state}
                    )

        try:
            health = await waba.account_health()
            await repository.update_waba_connection_sync(
                payload.waba_id,
                display_phone_number=health.get("display_phone_number"),
                verified_name=health.get("verified_name"),
            )
        except WABAError:
            pass

        refreshed = await repository.get_active_waba_connection()
        return {
            "connection": refreshed or connection,
            "subscribed": subscribed,
            "subscribe_error": subscribe_error,
            "contacts_sync": contacts_sync,
            "history_sync": history_sync,
        }

    @router.post("/api/waba/coexistence/sync")
    async def retry_coexistence_sync(
        payload: CoexistenceSyncRequest, _: dict[str, Any] = Depends(admin_user)
    ) -> dict[str, Any]:
        active = await repository.get_active_waba_connection(
            include_decrypted_token=True, encryption_key=settings.effective_encryption_key
        )
        if not active:
            raise HTTPException(status_code=404, detail="No active Coexistence connection found")
        if active.get("connection_mode") != "coexistence":
            raise HTTPException(status_code=409, detail="Active connection is not in Coexistence mode")
        if not active.get("sync_window_open") or active.get("status") not in {"connected", "reconnected"}:
            raise HTTPException(
                status_code=409,
                detail="Meta's 24-hour Coexistence sync window is unavailable or expired. Re-onboard to sync history again.",
            )
        access_token = str(active.get("access_token") or "").strip()
        if not access_token:
            raise HTTPException(
                status_code=409,
                detail="Active Coexistence access token is missing. Reconnect WhatsApp Business App.",
            )
        phone_number_id = str(active["phone_number_id"])
        waba_id = str(active["waba_id"])
        targets = (
            ("smb_app_state_sync", "history")
            if payload.sync_type == "both"
            else (payload.sync_type,)
        )
        results: dict[str, dict[str, Any]] = {}
        for sync_type in targets:
            field_name = (
                "contacts_sync_status" if sync_type == "smb_app_state_sync" else "history_sync_status"
            )
            try:
                await waba.trigger_coexistence_sync(phone_number_id, sync_type, access_token)
                results[sync_type] = {"status": "requested"}
                await repository.update_waba_connection_sync(waba_id, **{field_name: "requested"})
            except WABAError as exc:
                state = "declined" if exc.code == 131000 else "failed"
                results[sync_type] = {"status": state, "error": str(exc)}
                await repository.update_waba_connection_sync(waba_id, **{field_name: state})
        return {
            "connection": await repository.get_active_waba_connection(),
            "results": results,
        }

    @router.post("/api/waba/coexistence/disconnect")
    async def disconnect_coexistence(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
        disconnected = await repository.disconnect_active_waba_connection(
            status_value="disconnected", reason="Disconnected by admin"
        )
        if hasattr(waba, "invalidate_connection_cache"):
            waba.invalidate_connection_cache()
        return {"connection": disconnected}

    @router.get("/api/waba/status")
    async def waba_status(_: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        active_conn = (
            await repository.get_active_waba_connection()
            if hasattr(repository, "get_active_waba_connection")
            else None
        )
        conn_info = (
            await waba.active_connection_info()
            if hasattr(waba, "active_connection_info")
            else {
                "configured": waba.configured,
                "waba_id": settings.meta_waba_id,
                "phone_number_id": settings.meta_phone_number_id,
                "business_id": settings.meta_business_id,
                "connection_mode": "cloud_api_only",
                "source": "env",
            }
        )
        connection_mode = str(
            (active_conn or {}).get("connection_mode")
            or conn_info.get("connection_mode")
            or "cloud_api_only"
        )
        is_configured = bool(conn_info.get("configured") or waba.configured)
        result: dict[str, Any] = {
            "configured": is_configured,
            "phone_number_id": (active_conn or {}).get("phone_number_id")
            or conn_info.get("phone_number_id")
            or settings.meta_phone_number_id,
            "waba_id": (active_conn or {}).get("waba_id")
            or conn_info.get("waba_id")
            or settings.meta_waba_id,
            "business_id": (active_conn or {}).get("business_id")
            or conn_info.get("business_id")
            or settings.meta_business_id,
            "api_version": settings.meta_api_version,
            "webhook_verification_configured": bool(settings.meta_webhook_verify_token),
            "signature_validation_configured": bool(
                settings.meta_app_secret or settings.col_hub_webhook_secret
            ),
            "connection_mode": connection_mode,
            "connection_status": (active_conn or {}).get("status")
            or ("env_fallback" if is_configured else "disconnected"),
            "connection_source": "database" if active_conn else "env",
            "onboarded_at": (active_conn or {}).get("onboarded_at"),
            "sync_window_open": bool((active_conn or {}).get("sync_window_open")),
            "sync_window_expires_at": (active_conn or {}).get("sync_window_expires_at"),
            "contacts_sync_status": (active_conn or {}).get("contacts_sync_status"),
            "history_sync_status": (active_conn or {}).get("history_sync_status"),
            "last_echo_at": (active_conn or {}).get("last_echo_at"),
            "keepalive_days_idle": (active_conn or {}).get("keepalive_days_idle"),
            "keepalive_warning": bool((active_conn or {}).get("keepalive_warning")),
            "effective_mps_cap": (
                META_COEXISTENCE_MPS if connection_mode == "coexistence" else META_DEFAULT_MPS
            ),
        }
        if active_conn and active_conn.get("display_phone_number"):
            result["display_phone_number"] = active_conn["display_phone_number"]
        if active_conn and active_conn.get("verified_name"):
            result["verified_name"] = active_conn["verified_name"]
        if is_configured and (not active_conn or active_conn.get("status") not in {"disconnected", "offboarded"}):
            try:
                result.update(await waba.account_health())
            except WABAError:
                # Configuration status remains useful, but never invent live Meta health.
                result["health_error"] = "Live Meta account health is temporarily unavailable"
        return result

    @router.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return router
