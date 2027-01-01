"""Async PostgreSQL schema and session management."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .config import Settings


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class User(Base, TimestampMixin):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160), default="Mechman Admin")
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(30), default="admin")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    token_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class Contact(Base, TimestampMixin):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), default="WhatsApp contact")
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255))
    company: Mapped[str | None] = mapped_column(String(200))
    designation: Mapped[str | None] = mapped_column(String(160))
    city: Mapped[str | None] = mapped_column(String(120))
    lead_stage: Mapped[str] = mapped_column(String(30), default="new", index=True)
    lead_status: Mapped[str] = mapped_column(String(20), default="open", server_default="open")
    source: Mapped[str] = mapped_column(String(40), default="whatsapp")
    assigned_to: Mapped[str | None] = mapped_column(String(160))
    notes: Mapped[str | None] = mapped_column(Text)


class ContactConsent(Base, TimestampMixin):
    """Auditable WhatsApp marketing consent, kept separate from legacy contacts."""

    __tablename__ = "contact_consents"
    contact_id: Mapped[int] = mapped_column(
        ForeignKey("contacts.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(20), default="unknown", index=True)
    source: Mapped[str | None] = mapped_column(String(120))
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class WhatsAppMarketingStop(Base):
    __tablename__ = "whatsapp_marketing_stops"
    phone: Mapped[str] = mapped_column(String(32), primary_key=True)
    stopped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecipientList(Base, TimestampMixin):
    __tablename__ = "recipient_lists"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text)
    list_type: Mapped[str] = mapped_column(String(20), default="static")
    filters: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class RecipientListMember(Base):
    __tablename__ = "recipient_list_members"
    __table_args__ = (UniqueConstraint("list_id", "contact_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[int] = mapped_column(
        ForeignKey("recipient_lists.id", ondelete="CASCADE"), index=True
    )
    contact_id: Mapped[int] = mapped_column(
        ForeignKey("contacts.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Conversation(Base, TimestampMixin):
    __tablename__ = "conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int] = mapped_column(
        ForeignKey("contacts.id", ondelete="CASCADE"), unique=True
    )
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    display_name: Mapped[str | None] = mapped_column(String(160))
    language: Mapped[str] = mapped_column(String(8), default="en")
    bot_state: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_taken_over: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    taken_over_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    contact: Mapped[Contact] = relationship()
    messages: Mapped[list[Message]] = relationship(back_populates="conversation")


class Message(Base, TimestampMixin):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    wa_message_id: Mapped[str | None] = mapped_column(String(200), unique=True, index=True)
    direction: Mapped[str] = mapped_column(String(12), index=True)
    message_type: Mapped[str] = mapped_column(String(40), default="text")
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(30), default="received", index=True)
    sender: Mapped[str] = mapped_column(String(30), default="customer")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    conversation: Mapped[Conversation] = relationship(back_populates="messages")


Index(
    "ix_messages_conversation_activity",
    Message.conversation_id, Message.occurred_at.desc(), Message.id.desc(),
)


class BotReplyJob(Base):
    __tablename__ = "bot_reply_jobs"
    __table_args__ = (
        Index("ix_bot_reply_jobs_status_id", "status", "message_id"),
        Index("ix_bot_reply_jobs_conversation_status", "conversation_id", "status", "message_id"),
    )

    message_id: Mapped[int] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True,
    )
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
    )
    status: Mapped[str] = mapped_column(String(20), default="pending")
    claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


class Meeting(Base, TimestampMixin):
    __tablename__ = "meetings"
    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), index=True)
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id"), index=True)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(160))
    email: Mapped[str | None] = mapped_column(String(255))
    company: Mapped[str] = mapped_column(String(200), default="")
    interest: Mapped[str] = mapped_column(String(255), default="General enquiry")
    purpose: Mapped[str] = mapped_column(Text)
    meeting_mode: Mapped[str] = mapped_column(String(100), default="WhatsApp or phone call")
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(30), default="requested", index=True)
    lead_stage: Mapped[str] = mapped_column(String(30), default="new", index=True)
    source: Mapped[str] = mapped_column(String(40), default="web_form")
    assigned_to: Mapped[str | None] = mapped_column(String(160))
    notes: Mapped[str | None] = mapped_column(Text)
    contact: Mapped[Contact] = relationship()


class MeetingHistory(Base):
    __tablename__ = "meeting_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str] = mapped_column(String(80))
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    changed_by: Mapped[str] = mapped_column(String(100), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MessageTemplate(Base, TimestampMixin):
    __tablename__ = "message_templates"
    __table_args__ = (UniqueConstraint("name", "language", name="uq_template_name_language"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(512), index=True)
    language: Mapped[str] = mapped_column(String(20), default="en_US")
    category: Mapped[str] = mapped_column(String(30), default="UTILITY")
    status: Mapped[str] = mapped_column(String(30), default="DRAFT", index=True)
    meta_template_id: Mapped[str | None] = mapped_column(String(100))
    header: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    footer: Mapped[str | None] = mapped_column(Text)
    buttons: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    variables: Mapped[list[str]] = mapped_column(JSONB, default=list)
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    header_format: Mapped[str] = mapped_column(String(20), default="NONE")
    header_sample_handle: Mapped[str | None] = mapped_column(String(2048))


class MediaAsset(Base, TimestampMixin):
    __tablename__ = "media_assets"
    id: Mapped[int] = mapped_column(primary_key=True)
    original_name: Mapped[str] = mapped_column(String(255))
    storage_name: Mapped[str] = mapped_column(String(255), unique=True)
    mime_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    meta_media_id: Mapped[str | None] = mapped_column(String(200))


class DMFlow(Base, TimestampMixin):
    __tablename__ = "dm_flows"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    trigger_type: Mapped[str] = mapped_column(
        String(30), default="campaign", server_default="campaign", index=True
    )
    trigger_config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    priority: Mapped[int] = mapped_column(Integer, default=100, server_default="100", index=True)
    draft_graph: Mapped[dict[str, Any]] = mapped_column(JSONB)
    draft_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(30), default="draft", index=True)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_by: Mapped[str] = mapped_column(String(100), default="admin")


class DMFlowVersion(Base):
    __tablename__ = "dm_flow_versions"
    __table_args__ = (UniqueConstraint("flow_id", "version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    flow_id: Mapped[int] = mapped_column(ForeignKey("dm_flows.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    graph: Mapped[dict[str, Any]] = mapped_column(JSONB)
    checksum: Mapped[str] = mapped_column(String(64), index=True)
    published_by: Mapped[str] = mapped_column(String(100))
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class Campaign(Base, TimestampMixin):
    __tablename__ = "campaigns"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(180), index=True)
    template_id: Mapped[int] = mapped_column(ForeignKey("message_templates.id"), index=True)
    list_id: Mapped[int | None] = mapped_column(
        ForeignKey("recipient_lists.id", ondelete="SET NULL"), index=True
    )
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("media_assets.id"), index=True)
    dm_flow_version_id: Mapped[int | None] = mapped_column(
        ForeignKey("dm_flow_versions.id", ondelete="RESTRICT"), index=True
    )
    source_type: Mapped[str] = mapped_column(String(20), default="csv")
    schedule_type: Mapped[str] = mapped_column(String(20), default="once")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    timezone: Mapped[str] = mapped_column(String(60), default="Asia/Kolkata")
    status: Mapped[str] = mapped_column(String(30), default="scheduled", index=True)
    parameter_mapping: Mapped[list[str]] = mapped_column(JSONB, default=list)
    throttle_seconds: Mapped[float] = mapped_column(Float, default=10.0)
    total_recipients: Mapped[int] = mapped_column(Integer, default=0)
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    delivered_count: Mapped[int] = mapped_column(Integer, default=0)
    read_count: Mapped[int] = mapped_column(Integer, default=0)
    uncertain_count: Mapped[int] = mapped_column(Integer, default=0)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(100), default="admin")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    archived_by: Mapped[str | None] = mapped_column(String(100))
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, index=True)
    request_hash: Mapped[str | None] = mapped_column(String(64))
    retry_of_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"), unique=True, index=True
    )
    throttled_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    throttle_reason: Mapped[str | None] = mapped_column(Text)


class CampaignRecipient(Base):
    __tablename__ = "campaign_recipients"
    __table_args__ = (UniqueConstraint("campaign_id", "phone"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id"), index=True)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str | None] = mapped_column(String(160))
    variables: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    consent_source: Mapped[str] = mapped_column(String(120))
    consent_captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consent_evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CampaignEvent(Base):
    __tablename__ = "campaign_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str] = mapped_column(String(40), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    old_status: Mapped[str | None] = mapped_column(String(30))
    new_status: Mapped[str | None] = mapped_column(String(30))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class CampaignRun(Base):
    __tablename__ = "campaign_runs"
    __table_args__ = (UniqueConstraint("campaign_id", "run_number"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    run_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), default="running", index=True)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    worker_token: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CampaignDelivery(Base):
    __tablename__ = "campaign_deliveries"
    __table_args__ = (UniqueConstraint("run_id", "recipient_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("campaign_runs.id", ondelete="CASCADE"), index=True
    )
    recipient_id: Mapped[int] = mapped_column(
        ForeignKey("campaign_recipients.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    wa_message_id: Mapped[str | None] = mapped_column(String(200), unique=True, index=True)
    rendered_parameters: Mapped[list[str]] = mapped_column(JSONB, default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    meta_error_code: Mapped[int | None] = mapped_column(Integer)
    meta_error_subcode: Mapped[int | None] = mapped_column(Integer)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DMFlowExecution(Base, TimestampMixin):
    __tablename__ = "dm_flow_executions"
    id: Mapped[int] = mapped_column(primary_key=True)
    flow_version_id: Mapped[int] = mapped_column(
        ForeignKey("dm_flow_versions.id", ondelete="RESTRICT"), index=True
    )
    campaign_id: Mapped[int | None] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    campaign_delivery_id: Mapped[int | None] = mapped_column(
        ForeignKey("campaign_deliveries.id", ondelete="CASCADE"), unique=True, index=True
    )
    trigger_source: Mapped[str] = mapped_column(
        String(30), default="campaign", server_default="campaign", index=True
    )
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True
    )
    phone: Mapped[str] = mapped_column(String(32), index=True)
    root_wa_message_id: Mapped[str | None] = mapped_column(String(200), unique=True, index=True)
    current_node_id: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(30), default="running", index=True)
    variables: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    wake_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_inbound_message_id: Mapped[str | None] = mapped_column(
        String(200), unique=True, index=True
    )
    error: Mapped[str | None] = mapped_column(Text)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DMFlowExecutionEvent(Base):
    __tablename__ = "dm_flow_execution_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    execution_id: Mapped[int] = mapped_column(
        ForeignKey("dm_flow_executions.id", ondelete="CASCADE"), index=True
    )
    event_type: Mapped[str] = mapped_column(String(50), index=True)
    node_id: Mapped[str | None] = mapped_column(String(80))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class AppSetting(Base):
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WhatsAppSendPacing(Base):
    __tablename__ = "whatsapp_send_pacing"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    lease_token: Mapped[str | None] = mapped_column(String(36))


class CampaignRecipientWindow(Base):
    __tablename__ = "campaign_recipient_windows"
    __table_args__ = (Index("ix_campaign_recipient_windows_expiry", "sender_id", "expires_at"),)
    sender_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    phone: Mapped[str] = mapped_column(String(32), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationDelivery(Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (UniqueConstraint("meeting_id", "notification_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings.id", ondelete="CASCADE"), index=True
    )
    notification_key: Mapped[str] = mapped_column(String(100))
    recipient: Mapped[str] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30), default="sent")
    error: Mapped[str | None] = mapped_column(Text)
    wa_message_id: Mapped[str | None] = mapped_column(String(200), index=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EarlyMessageReceipt(Base):
    __tablename__ = "early_message_receipts"
    wa_message_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    status: Mapped[str] = mapped_column(String(30))
    error: Mapped[str | None] = mapped_column(Text)
    meta_error_code: Mapped[int | None] = mapped_column(Integer)
    meta_error_subcode: Mapped[int | None] = mapped_column(Integer)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class ManualMessageSend(Base):
    __tablename__ = "manual_message_sends"
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(30))
    wa_message_id: Mapped[str | None] = mapped_column(String(200))


class WabaBillingEvent(Base):
    """Deduplicated outbound WhatsApp message ledger keyed by provider message ID."""

    __tablename__ = "waba_billing_events"
    __table_args__ = (
        Index("ix_waba_billing_events_occurred_at", "occurred_at"),
        Index("ix_waba_billing_events_category_status", "category", "status"),
    )

    wa_message_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    source: Mapped[str] = mapped_column(String(30), default="unknown", index=True)
    category: Mapped[str] = mapped_column(String(30), default="unknown")
    billable: Mapped[bool | None] = mapped_column(Boolean)
    pricing_model: Mapped[str | None] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(30), default="accepted")
    meta_error_code: Mapped[int | None] = mapped_column(Integer)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WABAConnection(Base, TimestampMixin):
    """Encrypted Tech Provider / Coexistence WhatsApp Business Account connection."""

    __tablename__ = "waba_connections"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[str | None] = mapped_column(String(64), index=True)
    waba_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    phone_number_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_phone_number: Mapped[str | None] = mapped_column(String(64))
    verified_name: Mapped[str | None] = mapped_column(String(200))
    access_token_encrypted: Mapped[str | None] = mapped_column(Text)
    connection_mode: Mapped[str] = mapped_column(
        String(30), default="coexistence", server_default="coexistence"
    )
    status: Mapped[str] = mapped_column(
        String(30), default="connected", server_default="connected", index=True
    )
    onboarded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    contacts_sync_status: Mapped[str] = mapped_column(
        String(30), default="pending", server_default="pending"
    )
    history_sync_status: Mapped[str] = mapped_column(
        String(30), default="pending", server_default="pending"
    )
    last_echo_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_webhook_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", index=True
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class BillingRecharge(Base):
    """Auditable wallet top-ups and Meta Business Suite balance checkpoints."""

    __tablename__ = "billing_recharges"
    __table_args__ = (Index("ix_billing_recharges_recorded_at", "recorded_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    amount: Mapped[float] = mapped_column(Float)
    entry_type: Mapped[str] = mapped_column(String(20), default="recharge")
    currency: Mapped[str] = mapped_column(String(10), default="INR")
    note: Mapped[str] = mapped_column(Text, default="")
    recorded_by: Mapped[str] = mapped_column(String(100), default="admin")
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Deal(Base, TimestampMixin):
    __tablename__ = "deals"

    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int | None] = mapped_column(
        ForeignKey("contacts.id", ondelete="SET NULL"), index=True
    )
    title: Mapped[str] = mapped_column(String(200), index=True)
    company: Mapped[str | None] = mapped_column(String(200), index=True)
    product_line: Mapped[str] = mapped_column(
        String(80), default="Autodesk CAM", server_default="Autodesk CAM", index=True
    )
    seat_count: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    value_inr: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    stage: Mapped[str] = mapped_column(
        String(40), default="new", server_default="new", index=True
    )
    probability: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    owner_name: Mapped[str | None] = mapped_column(String(160), index=True)
    expected_close_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lost_reason: Mapped[str | None] = mapped_column(String(255))
    stage_entered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    notes: Mapped[str | None] = mapped_column(Text)


class CRMTask(Base, TimestampMixin):
    __tablename__ = "crm_tasks"
    __table_args__ = (Index("ix_crm_tasks_status_due", "status", "due_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int | None] = mapped_column(
        ForeignKey("contacts.id", ondelete="SET NULL"), index=True
    )
    deal_id: Mapped[int | None] = mapped_column(
        ForeignKey("deals.id", ondelete="SET NULL"), index=True
    )
    title: Mapped[str] = mapped_column(String(240))
    task_type: Mapped[str] = mapped_column(String(30), default="call", server_default="call")
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    priority: Mapped[str] = mapped_column(String(20), default="medium", server_default="medium")
    status: Mapped[str] = mapped_column(
        String(20), default="open", server_default="open", index=True
    )
    assigned_to: Mapped[str | None] = mapped_column(String(160), index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Database:
    def __init__(self, settings: Settings) -> None:
        url = settings.database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        self.engine = create_async_engine(url, pool_pre_ping=True)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def create_schema(self) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(text("SELECT pg_advisory_xact_lock(1296384836)"))
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_messages_conversation_activity "
                "ON messages (conversation_id, occurred_at DESC, id DESC)"
            ))
            # The app predates a migration runner. Keep this additive production
            # migration explicit and idempotent until Alembic is introduced.
            await connection.execute(
                text(
                    "ALTER TABLE message_templates "
                    "ADD COLUMN IF NOT EXISTS header_format VARCHAR(20) NOT NULL DEFAULT 'NONE'"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE message_templates "
                    "ADD COLUMN IF NOT EXISTS header_sample_handle VARCHAR(2048)"
                )
            )
            await connection.execute(
                text("ALTER TABLE notification_deliveries ADD COLUMN IF NOT EXISTS error TEXT")
            )
            await connection.execute(
                text("ALTER TABLE campaign_runs ADD COLUMN IF NOT EXISTS worker_token VARCHAR(36)")
            )
            await connection.execute(
                text("ALTER TABLE campaign_runs ADD COLUMN IF NOT EXISTS lease_until TIMESTAMPTZ")
            )
            await connection.execute(
                text("CREATE INDEX IF NOT EXISTS ix_notification_deliveries_wa_message_id "
                     "ON notification_deliveries (wa_message_id)")
            )
            await connection.execute(
                text(
                    "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS lead_status VARCHAR(20) NOT NULL DEFAULT 'open'"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS uncertain_count INTEGER NOT NULL DEFAULT 0"
                )
            )
            await connection.execute(
                text("ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ")
            )
            await connection.execute(
                text("ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS archived_by VARCHAR(100)")
            )
            await connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_campaigns_archived_at ON campaigns (archived_at)"
                )
            )
            await connection.execute(
                text("ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128)")
            )
            await connection.execute(
                text("ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS request_hash VARCHAR(64)")
            )
            await connection.execute(
                text(
                    "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS retry_of_run_id INTEGER REFERENCES campaign_runs(id) ON DELETE RESTRICT"
                )
            )
            await connection.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_campaigns_idempotency_key ON campaigns (idempotency_key) WHERE idempotency_key IS NOT NULL"
                )
            )
            await connection.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_campaigns_retry_of_run_id ON campaigns (retry_of_run_id) WHERE retry_of_run_id IS NOT NULL"
                )
            )
            await connection.execute(
                text("ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS throttled_until TIMESTAMPTZ")
            )
            await connection.execute(
                text("ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS throttle_reason TEXT")
            )
            await connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_campaigns_throttled_until ON campaigns (throttled_until)"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE campaign_deliveries ADD COLUMN IF NOT EXISTS meta_error_code INTEGER"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE campaign_deliveries ADD COLUMN IF NOT EXISTS meta_error_subcode INTEGER"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS dm_flow_version_id "
                    "INTEGER REFERENCES dm_flow_versions(id) ON DELETE RESTRICT"
                )
            )
            await connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_campaigns_dm_flow_version_id "
                    "ON campaigns (dm_flow_version_id)"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE users "
                    "ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE campaign_recipients "
                    "ADD COLUMN IF NOT EXISTS consent_evidence JSONB NOT NULL DEFAULT '{}'::jsonb"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE dm_flows "
                    "ADD COLUMN IF NOT EXISTS trigger_type VARCHAR(30) NOT NULL DEFAULT 'campaign'"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE dm_flows "
                    "ADD COLUMN IF NOT EXISTS trigger_config JSONB NOT NULL DEFAULT '{}'::jsonb"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE dm_flows "
                    "ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 100"
                )
            )
            await connection.execute(
                text(
                    "ALTER TABLE dm_flow_executions "
                    "ADD COLUMN IF NOT EXISTS trigger_source VARCHAR(30) NOT NULL DEFAULT 'campaign'"
                )
            )
            await connection.execute(
                text("ALTER TABLE dm_flow_executions ALTER COLUMN campaign_id DROP NOT NULL")
            )
            await connection.execute(
                text(
                    "ALTER TABLE dm_flow_executions ALTER COLUMN campaign_delivery_id DROP NOT NULL"
                )
            )
            await connection.execute(
                text("ALTER TABLE dm_flow_executions ALTER COLUMN root_wa_message_id DROP NOT NULL")
            )

    async def dispose(self) -> None:
        await self.engine.dispose()

    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session


def as_dict(model: Any) -> dict[str, Any]:
    return {column.key: getattr(model, column.key) for column in model.__table__.columns}
