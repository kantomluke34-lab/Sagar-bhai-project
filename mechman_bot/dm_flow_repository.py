"""Persistence and recovery for versioned WhatsApp DM flows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError

from .database import (
    Campaign,
    CampaignDelivery,
    CampaignRecipient,
    CampaignRun,
    Contact,
    Conversation,
    Database,
    DMFlow,
    DMFlowExecution,
    DMFlowExecutionEvent,
    DMFlowVersion,
    Message,
    as_dict,
)
from .delivery_state import phone_aliases
from .dm_flows import (
    CONTACT_FIELDS,
    TRIGGER_TYPES,
    VALID_LEAD_STAGES,
    choice_for_reply,
    graph_checksum,
    graph_indexes,
    matches_keyword_trigger,
    validate_flow_graph,
    validate_trigger_config,
)

FLOW_STEP_LEASE = timedelta(minutes=3)


class DMFlowRepository:
    database: Database

    # -- DM flows -------------------------------------------------------

    async def list_dm_flows(
        self, published_only: bool = False, trigger_type: str | None = None
    ) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            statement = (
                select(DMFlow).where(DMFlow.archived.is_(False)).order_by(DMFlow.updated_at.desc())
            )
            if published_only:
                statement = statement.where(DMFlow.status == "published")
            if trigger_type is not None:
                statement = statement.where(DMFlow.trigger_type == trigger_type)
            rows = (await session.scalars(statement)).all()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = as_dict(row)
                version = await session.scalar(
                    select(DMFlowVersion)
                    .where(DMFlowVersion.flow_id == row.id)
                    .order_by(DMFlowVersion.version.desc())
                    .limit(1)
                )
                item["published_version"] = as_dict(version) if version else None
                results.append(item)
            return results

    async def get_dm_flow(self, flow_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(DMFlow, flow_id)
            if not row:
                return None
            item = as_dict(row)
            versions = (
                await session.scalars(
                    select(DMFlowVersion)
                    .where(DMFlowVersion.flow_id == flow_id)
                    .order_by(DMFlowVersion.version.desc())
                )
            ).all()
            item["versions"] = [as_dict(version) for version in versions]
            item["published_version"] = item["versions"][0] if item["versions"] else None
            return item

    async def get_dm_flow_version(self, version_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            version = await session.get(DMFlowVersion, version_id)
            if not version:
                return None
            flow = await session.get(DMFlow, version.flow_id)
            if not flow:
                return None
            return {
                **as_dict(version),
                "flow_name": flow.name,
                "flow_archived": flow.archived,
                "trigger_type": flow.trigger_type,
            }

    async def create_dm_flow(
        self,
        name: str,
        description: str,
        graph: dict[str, Any],
        created_by: str,
        trigger_type: str = "campaign",
        trigger_config: dict[str, Any] | None = None,
        priority: int = 100,
    ) -> dict[str, Any]:
        cleaned_config = validate_trigger_config(trigger_type, trigger_config)
        validated = validate_flow_graph(graph, trigger_type=trigger_type)
        if isinstance(priority, bool) or not isinstance(priority, int) or not 1 <= priority <= 1000:
            raise ValueError("Flow priority must be an integer between 1 and 1000")
        async with self.database.session_factory() as session:
            row = DMFlow(
                name=name.strip(),
                description=description.strip(),
                trigger_type=trigger_type,
                trigger_config=cleaned_config,
                priority=priority,
                draft_graph=validated,
                created_by=created_by,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return {**as_dict(row), "versions": [], "published_version": None}

    async def update_dm_flow(
        self,
        flow_id: int,
        expected_version: int,
        name: str,
        description: str,
        graph: dict[str, Any],
        trigger_type: str | None = None,
        trigger_config: dict[str, Any] | None = None,
        priority: int | None = None,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(DMFlow, flow_id, with_for_update=True)
            if not row:
                return None
            if row.archived:
                raise ValueError("Archived flows cannot be edited")
            if row.draft_version != expected_version:
                raise ValueError("Flow changed in another session. Reload before saving.")
            effective_trigger_type = trigger_type if trigger_type is not None else row.trigger_type
            if trigger_config is not None:
                raw_config: dict[str, Any] | None = trigger_config
            elif effective_trigger_type == row.trigger_type:
                raw_config = row.trigger_config
            else:
                raw_config = {}
            effective_priority = row.priority if priority is None else priority
            if (
                isinstance(effective_priority, bool)
                or not isinstance(effective_priority, int)
                or not 1 <= effective_priority <= 1000
            ):
                raise ValueError("Flow priority must be an integer between 1 and 1000")
            cleaned_config = validate_trigger_config(effective_trigger_type, raw_config)
            validated = validate_flow_graph(graph, trigger_type=effective_trigger_type)
            row.name = name.strip()
            row.description = description.strip()
            row.trigger_type = effective_trigger_type
            row.trigger_config = cleaned_config
            row.priority = effective_priority
            row.draft_graph = validated
            row.draft_version += 1
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def publish_dm_flow(
        self, flow_id: int, expected_version: int, published_by: str
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            flow = await session.get(DMFlow, flow_id, with_for_update=True)
            if not flow:
                return None
            if flow.archived:
                raise ValueError("Archived flows cannot be published")
            if flow.draft_version != expected_version:
                raise ValueError("Flow changed in another session. Reload before publishing.")
            validate_trigger_config(flow.trigger_type, flow.trigger_config)
            graph = validate_flow_graph(flow.draft_graph, trigger_type=flow.trigger_type)
            checksum = graph_checksum(graph)
            latest = await session.scalar(
                select(DMFlowVersion)
                .where(DMFlowVersion.flow_id == flow_id)
                .order_by(DMFlowVersion.version.desc())
                .limit(1)
            )
            if latest and latest.checksum == checksum:
                flow.status = "published"
                await session.commit()
                return {
                    **as_dict(latest),
                    "trigger_type": flow.trigger_type,
                    "trigger_config": flow.trigger_config,
                    "priority": flow.priority,
                }
            version = DMFlowVersion(
                flow_id=flow.id,
                version=(latest.version + 1) if latest else 1,
                graph=graph,
                checksum=checksum,
                published_by=published_by,
            )
            session.add(version)
            flow.status = "published"
            await session.commit()
            await session.refresh(version)
            return {
                **as_dict(version),
                "trigger_type": flow.trigger_type,
                "trigger_config": flow.trigger_config,
                "priority": flow.priority,
            }

    async def duplicate_dm_flow(self, flow_id: int, created_by: str) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            source = await session.get(DMFlow, flow_id)
            if not source:
                return None
            row = DMFlow(
                name=f"{source.name} copy",
                description=source.description,
                trigger_type=source.trigger_type,
                trigger_config=json.loads(json.dumps(source.trigger_config or {})),
                priority=source.priority,
                draft_graph=json.loads(json.dumps(source.draft_graph)),
                created_by=created_by,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    async def archive_dm_flow(self, flow_id: int, expected_version: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = await session.get(DMFlow, flow_id, with_for_update=True)
            if not row:
                return None
            if row.draft_version != expected_version:
                raise ValueError("Flow changed in another session. Reload before archiving.")
            row.archived = True
            row.status = "archived"
            row.draft_version += 1
            await session.commit()
            await session.refresh(row)
            return as_dict(row)

    # -- DM flow executions --------------------------------------------

    async def create_dm_flow_execution(
        self, delivery_id: int, root_wa_message_id: str, *, creator_only: bool = False
    ) -> dict[str, Any] | None:
        if not root_wa_message_id:
            raise ValueError("Meta did not return a message ID for the flow execution")
        async with self.database.session_factory() as session:
            existing = await session.scalar(
                select(DMFlowExecution).where(DMFlowExecution.campaign_delivery_id == delivery_id)
            )
            if existing:
                return None if creator_only else as_dict(existing)
            record = await session.execute(
                select(CampaignDelivery, CampaignRun, Campaign, CampaignRecipient)
                .join(CampaignRun, CampaignRun.id == CampaignDelivery.run_id)
                .join(Campaign, Campaign.id == CampaignRun.campaign_id)
                .join(CampaignRecipient, CampaignRecipient.id == CampaignDelivery.recipient_id)
                .where(CampaignDelivery.id == delivery_id)
                .with_for_update(of=Campaign)
            )
            row = record.first()
            if not row:
                raise ValueError("Campaign delivery was not found")
            delivery, _run, campaign, recipient = row
            if campaign.archived_at:
                raise ValueError("Archived campaigns cannot start DM flow executions")
            if not campaign.dm_flow_version_id:
                return None
            if delivery.status not in {"accepted", "sent", "delivered", "read"}:
                raise ValueError("A flow can start only after Meta accepts the campaign message")
            version = await session.get(DMFlowVersion, campaign.dm_flow_version_id)
            if not version:
                raise ValueError("The campaign flow version no longer exists")
            nodes, _outgoing = graph_indexes(version.graph)
            start = next((node for node in nodes.values() if node["type"] == "start"), None)
            if not start:
                raise ValueError("The published flow has no campaign entry")
            conversation = await session.scalar(
                select(Conversation).where(Conversation.phone.in_(phone_aliases(recipient.phone)))
            )
            variables = json.loads(json.dumps(recipient.variables or {}, default=str))
            variables.update(
                {
                    "phone": recipient.phone,
                    "name": recipient.name or variables.get("name", ""),
                    "campaign_id": campaign.id,
                    "campaign_name": campaign.name,
                }
            )
            execution = DMFlowExecution(
                flow_version_id=version.id,
                campaign_id=campaign.id,
                campaign_delivery_id=delivery.id,
                conversation_id=conversation.id if conversation else None,
                phone=recipient.phone,
                root_wa_message_id=root_wa_message_id,
                current_node_id=start["id"],
                status="processing_start",
                variables=variables,
                wake_at=datetime.now(UTC) + FLOW_STEP_LEASE,
            )
            session.add(execution)
            try:
                await session.flush()
                session.add(
                    DMFlowExecutionEvent(
                        execution_id=execution.id,
                        event_type="execution_started",
                        node_id=start["id"],
                        details={"campaign_delivery_id": delivery.id},
                    )
                )
                await session.commit()
            except IntegrityError:
                # Only the creator may start external work for a new execution.
                await session.rollback()
                existing = await session.scalar(
                    select(DMFlowExecution).where(
                        DMFlowExecution.campaign_delivery_id == delivery_id
                    )
                )
                if existing:
                    return None if creator_only else as_dict(existing)
                raise
            await session.refresh(execution)
            return as_dict(execution)

    async def next_missing_dm_flow_execution(self) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            row = (
                await session.execute(
                    select(CampaignDelivery.id, CampaignDelivery.wa_message_id)
                    .join(CampaignRun, CampaignRun.id == CampaignDelivery.run_id)
                    .join(Campaign, Campaign.id == CampaignRun.campaign_id)
                    .outerjoin(
                        DMFlowExecution,
                        DMFlowExecution.campaign_delivery_id == CampaignDelivery.id,
                    )
                    .where(
                        Campaign.dm_flow_version_id.is_not(None),
                        Campaign.archived_at.is_(None),
                        CampaignDelivery.status.in_({"accepted", "sent", "delivered", "read"}),
                        CampaignDelivery.wa_message_id.is_not(None),
                        DMFlowExecution.id.is_(None),
                    )
                    .order_by(CampaignDelivery.id)
                    .limit(1)
                )
            ).first()
            if not row:
                return None
            delivery_id, wa_message_id = row
            return {"delivery_id": delivery_id, "wa_message_id": wa_message_id}

    async def get_dm_flow_execution(self, execution_id: int) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id)
            if not execution:
                return None
            version = await session.get(DMFlowVersion, execution.flow_version_id)
            flow = await session.get(DMFlow, version.flow_id) if version else None
            item = as_dict(execution)
            item["graph"] = version.graph if version else None
            item["flow_name"] = flow.name if flow else "Deleted flow"
            item["flow_version"] = version.version if version else None
            return item

    async def list_dm_flow_executions(
        self, flow_id: int | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            statement = (
                select(DMFlowExecution, DMFlowVersion, DMFlow)
                .join(DMFlowVersion, DMFlowVersion.id == DMFlowExecution.flow_version_id)
                .join(DMFlow, DMFlow.id == DMFlowVersion.flow_id)
                .order_by(DMFlowExecution.created_at.desc())
                .limit(min(max(limit, 1), 500))
            )
            if flow_id is not None:
                statement = statement.where(DMFlow.id == flow_id)
            rows = (await session.execute(statement)).all()
            return [
                {
                    **as_dict(execution),
                    "flow_name": flow.name,
                    "flow_version": version.version,
                }
                for execution, version, flow in rows
            ]

    async def dm_flow_execution_events(self, execution_id: int) -> list[dict[str, Any]]:
        async with self.database.session_factory() as session:
            rows = (
                await session.scalars(
                    select(DMFlowExecutionEvent)
                    .where(DMFlowExecutionEvent.execution_id == execution_id)
                    .order_by(DMFlowExecutionEvent.id)
                )
            ).all()
            return [as_dict(row) for row in rows]

    async def claim_dm_flow_inbound(
        self,
        phone: str,
        inbound_message_id: str,
        *,
        context_message_id: str | None = None,
        execution_id: int | None = None,
        conversation_id: int | None = None,
        text: str = "",
        payload: str | None = None,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            already_claimed = await session.scalar(
                select(DMFlowExecution.id).where(
                    or_(
                        DMFlowExecution.last_inbound_message_id == inbound_message_id,
                        DMFlowExecution.root_wa_message_id == inbound_message_id,
                    )
                )
            )
            if already_claimed is not None:
                return None
            if context_message_id and execution_id is None:
                execution_id = await session.scalar(
                    select(DMFlowExecution.id).where(
                        DMFlowExecution.root_wa_message_id == context_message_id
                    )
                )
                if execution_id is None:
                    context_message = await session.scalar(
                        select(Message).where(
                            Message.wa_message_id == context_message_id,
                            Message.sender == "dm_flow",
                        )
                    )
                    metadata = context_message.metadata_json if context_message else {}
                    candidate = (metadata or {}).get("dm_flow_execution_id")
                    execution_id = int(candidate) if str(candidate or "").isdigit() else None
                if execution_id is None:
                    return None
            statement = select(DMFlowExecution).where(
                DMFlowExecution.status == "waiting_reply",
                DMFlowExecution.phone.in_(phone_aliases(phone)),
            )
            if execution_id is not None:
                execution = await session.scalar(
                    statement.where(DMFlowExecution.id == execution_id).with_for_update()
                )
            else:
                candidates = list(
                    (
                        await session.scalars(
                            statement.order_by(DMFlowExecution.updated_at.desc())
                            .limit(5)
                            .with_for_update()
                        )
                    ).all()
                )
                if not candidates:
                    execution = None
                elif len(candidates) == 1:
                    execution = candidates[0]
                else:
                    # Disambiguate when a contact has multiple waiting campaign flows.
                    matched_candidates: list[DMFlowExecution] = []
                    for candidate in candidates:
                        version = await session.get(DMFlowVersion, candidate.flow_version_id)
                        if not version or not version.graph:
                            continue
                        nodes, _ = graph_indexes(version.graph)
                        current_node = nodes.get(candidate.current_node_id)
                        if not current_node:
                            continue
                        if current_node["type"] in {"reply_router", "send_buttons"} and choice_for_reply(
                            current_node, text, payload
                        ):
                            matched_candidates.append(candidate)
                    if len(matched_candidates) == 1:
                        execution = matched_candidates[0]
                    else:
                        session.add(
                            DMFlowExecutionEvent(
                                execution_id=candidates[0].id,
                                event_type="ambiguous_reply_skipped",
                                node_id=candidates[0].current_node_id,
                                details={
                                    "message_id": inbound_message_id,
                                    "waiting_execution_ids": [item.id for item in candidates],
                                    "matched_count": len(matched_candidates),
                                },
                            )
                        )
                        await session.commit()
                        return None
            if not execution:
                return None
            if execution.last_inbound_message_id == inbound_message_id:
                return None
            variables = dict(execution.variables or {})
            variables["_pending_inbound"] = {"text": text, "payload": payload}
            execution.variables = variables
            execution.status = "processing_reply"
            execution.wake_at = datetime.now(UTC) + FLOW_STEP_LEASE
            execution.last_inbound_message_id = inbound_message_id
            if conversation_id:
                execution.conversation_id = conversation_id
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution.id,
                    event_type="inbound_claimed",
                    node_id=execution.current_node_id,
                    details={
                        "message_id": inbound_message_id,
                        "context_message_id": context_message_id,
                    },
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                duplicate_claim = await session.scalar(
                    select(DMFlowExecution.id).where(
                        DMFlowExecution.last_inbound_message_id == inbound_message_id
                    )
                )
                if duplicate_claim is not None:
                    return None
                raise
            return await self.get_dm_flow_execution(execution.id)

    async def fail_stalled_dm_flow_executions(self) -> None:
        now = datetime.now(UTC)
        async with self.database.session_factory() as session, session.begin():
            stalled = await session.scalars(
                select(DMFlowExecution)
                .where(
                    DMFlowExecution.status == "running",
                    or_(
                        DMFlowExecution.wake_at <= now,
                        and_(
                            DMFlowExecution.wake_at.is_(None),
                            DMFlowExecution.updated_at <= now - FLOW_STEP_LEASE,
                        ),
                    ),
                )
                .order_by(DMFlowExecution.id)
                .limit(50)
                .with_for_update(skip_locked=True)
            )
            for execution in stalled:
                execution.status = "failed"
                execution.error = "The worker stopped during this step. Check WhatsApp before sending again."
                execution.completed_at = now
                execution.wake_at = None
                session.add(DMFlowExecutionEvent(
                    execution_id=execution.id,
                    event_type="execution_interrupted",
                    node_id=execution.current_node_id,
                    details={"delivery_requires_review": True},
                ))

    async def claim_due_dm_flow_execution(self) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.scalar(
                select(DMFlowExecution)
                .where(
                    DMFlowExecution.status.in_(
                        {
                            "waiting_delay",
                            "waiting_reply",
                            "processing_start",
                            "processing_reply",
                            "processing_delay",
                            "processing_timeout",
                        }
                    ),
                    DMFlowExecution.wake_at.is_not(None),
                    DMFlowExecution.wake_at <= datetime.now(UTC),
                )
                .order_by(DMFlowExecution.wake_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if not execution:
                return None
            previous_status = execution.status
            resumed_from = {
                "processing_delay": "waiting_delay",
                "processing_timeout": "waiting_reply",
            }.get(previous_status, previous_status)
            execution.status = {
                "waiting_delay": "processing_delay",
                "waiting_reply": "processing_timeout",
            }.get(previous_status, previous_status)
            execution.wake_at = datetime.now(UTC) + FLOW_STEP_LEASE
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution.id,
                    event_type="execution_claimed",
                    node_id=execution.current_node_id,
                    details={"resumed_from": resumed_from},
                )
            )
            await session.commit()
            item = await self.get_dm_flow_execution(execution.id)
            if item:
                item["resumed_from"] = resumed_from
            return item

    async def set_dm_flow_execution_state(
        self,
        execution_id: int,
        *,
        current_node_id: str | None = None,
        status: str | None = None,
        variables: dict[str, Any] | None = None,
        wake_at: datetime | None = None,
        error: str | None = None,
        event_type: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id, with_for_update=True)
            if not execution:
                return None
            if current_node_id is not None:
                execution.current_node_id = current_node_id
            if status is not None:
                execution.status = status
            if variables is not None:
                execution.variables = json.loads(json.dumps(variables, default=str))
            execution.wake_at = datetime.now(UTC) + FLOW_STEP_LEASE if status == "running" else wake_at
            execution.error = error
            if status in {"completed", "expired", "failed", "cancelled", "handed_off"}:
                execution.completed_at = datetime.now(UTC)
            if event_type:
                session.add(
                    DMFlowExecutionEvent(
                        execution_id=execution.id,
                        event_type=event_type,
                        node_id=current_node_id or execution.current_node_id,
                        details=json.loads(json.dumps(details or {}, default=str)),
                    )
                )
            await session.commit()
            await session.refresh(execution)
            return as_dict(execution)

    async def bind_dm_flow_conversation(self, execution_id: int, conversation_id: int) -> None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id)
            if execution:
                execution.conversation_id = conversation_id
                await session.commit()

    async def add_dm_flow_execution_event(
        self,
        execution_id: int,
        event_type: str,
        *,
        node_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        async with self.database.session_factory() as session:
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution_id,
                    event_type=event_type,
                    node_id=node_id,
                    details=json.loads(json.dumps(details or {}, default=str)),
                )
            )
            await session.commit()

    async def cancel_dm_flow_execution(
        self, execution_id: int, actor: str
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id, with_for_update=True)
            if not execution:
                return None
            if execution.status in {"completed", "cancelled", "handed_off"}:
                raise ValueError(f"Execution is already {execution.status}")
            old_status = execution.status
            execution.status = "cancelled"
            execution.wake_at = None
            execution.completed_at = datetime.now(UTC)
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution.id,
                    event_type="cancelled_by_operator",
                    node_id=execution.current_node_id,
                    details={"actor": actor, "previous_status": old_status},
                )
            )
            await session.commit()
            return await self.get_dm_flow_execution(execution.id)

    async def resume_dm_flow_execution(
        self, execution_id: int, actor: str
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            execution = await session.get(DMFlowExecution, execution_id, with_for_update=True)
            if not execution:
                return None
            if execution.status not in {"failed", "expired"}:
                raise ValueError("Only failed or expired executions can be resumed")
            old_status = execution.status
            execution.status = "processing_start"
            execution.error = None
            execution.completed_at = None
            execution.wake_at = datetime.now(UTC)
            session.add(
                DMFlowExecutionEvent(
                    execution_id=execution.id,
                    event_type="resumed_by_operator",
                    node_id=execution.current_node_id,
                    details={"actor": actor, "previous_status": old_status},
                )
            )
            await session.commit()
            return await self.get_dm_flow_execution(execution.id)

    async def update_contact_from_flow(
        self, phone: str, field: str, value: str, *, append: bool = False
    ) -> None:
        if field not in CONTACT_FIELDS:
            raise ValueError(f"Unsupported contact field: {field}")
        cleaned = value.strip()
        if field == "lead_stage":
            lowered = cleaned.lower()
            if lowered not in VALID_LEAD_STAGES:
                raise ValueError(f"Invalid lead_stage value from flow: {cleaned}")
            cleaned = lowered
        async with self.database.session_factory() as session:
            contact = await session.scalar(
                select(Contact).where(Contact.phone.in_(phone_aliases(phone))).limit(1)
            )
            if not contact:
                contact = Contact(name="WhatsApp contact", phone=phone, source="dm_flow")
                session.add(contact)
                await session.flush()
            if field == "notes" and append and contact.notes:
                cleaned = f"{contact.notes.rstrip()}\n{cleaned}" if cleaned else contact.notes
            setattr(contact, field, cleaned or None)
            await session.commit()

    async def find_matching_inbound_flow(
        self,
        phone: str,
        conversation_id: int,
        text: str,
        *,
        is_first_inbound: bool = False,
    ) -> dict[str, Any] | None:
        async with self.database.session_factory() as session:
            latest_versions = (
                select(
                    DMFlowVersion.flow_id,
                    func.max(DMFlowVersion.version).label("max_version"),
                )
                .group_by(DMFlowVersion.flow_id)
                .subquery()
            )
            rows = (
                await session.execute(
                    select(DMFlow, DMFlowVersion)
                    .join(latest_versions, latest_versions.c.flow_id == DMFlow.id)
                    .join(
                        DMFlowVersion,
                        and_(
                            DMFlowVersion.flow_id == latest_versions.c.flow_id,
                            DMFlowVersion.version == latest_versions.c.max_version,
                        ),
                    )
                    .where(
                        DMFlow.archived.is_(False),
                        DMFlow.status == "published",
                        DMFlow.trigger_type.in_(("keyword", "first_inbound")),
                    )
                    .order_by(DMFlow.priority.asc(), DMFlow.id.asc())
                )
            ).all()
            if not rows:
                return None

            flow_ids = [flow.id for flow, _ in rows]
            identity_filters = [DMFlowExecution.phone.in_(phone_aliases(phone))]
            if conversation_id:
                identity_filters.append(DMFlowExecution.conversation_id == conversation_id)
            last_run_rows = (
                await session.execute(
                    select(DMFlowVersion.flow_id, func.max(DMFlowExecution.created_at))
                    .join(DMFlowVersion, DMFlowVersion.id == DMFlowExecution.flow_version_id)
                    .where(
                        or_(*identity_filters),
                        DMFlowVersion.flow_id.in_(flow_ids),
                    )
                    .group_by(DMFlowVersion.flow_id)
                )
            ).all()
            last_triggered_by_flow: dict[int, datetime] = {
                flow_id: last_at for flow_id, last_at in last_run_rows if last_at is not None
            }
            now = datetime.now(UTC)

            def within_cooldown(flow_id: int, cooldown_minutes: int) -> bool:
                if cooldown_minutes <= 0:
                    return False
                last_at = last_triggered_by_flow.get(flow_id)
                if last_at is None:
                    return False
                aware_last = last_at.replace(tzinfo=UTC) if last_at.tzinfo is None else last_at
                return now - aware_last < timedelta(minutes=cooldown_minutes)

            for flow, version in rows:
                if flow.trigger_type != "keyword":
                    continue
                config = flow.trigger_config or {}
                matched_kw = matches_keyword_trigger(text, config)
                if not matched_kw:
                    continue
                cooldown_minutes = int(config.get("cooldown_minutes") or 0)
                if within_cooldown(flow.id, cooldown_minutes):
                    continue
                return {
                    "flow": as_dict(flow),
                    "version": as_dict(version),
                    "matched_keyword": matched_kw,
                }

            if is_first_inbound:
                for flow, version in rows:
                    if flow.trigger_type != "first_inbound":
                        continue
                    config = flow.trigger_config or {}
                    raw_cd = config.get("cooldown_minutes")
                    cooldown_minutes = 1440 if raw_cd is None else int(raw_cd)
                    if within_cooldown(flow.id, cooldown_minutes):
                        continue
                    return {
                        "flow": as_dict(flow),
                        "version": as_dict(version),
                        "matched_keyword": None,
                    }

            return None

    async def create_triggered_dm_flow_execution(
        self,
        *,
        flow_version_id: int,
        phone: str,
        conversation_id: int,
        trigger_source: str,
        root_wa_message_id: str | None = None,
        initial_variables: dict[str, Any] | None = None,
        actor: str | None = None,
    ) -> dict[str, Any] | None:
        if trigger_source not in TRIGGER_TYPES:
            raise ValueError(f"Unsupported trigger source: {trigger_source}")
        root_msg_id = root_wa_message_id or None
        now = datetime.now(UTC)
        async with self.database.session_factory() as session:
            if root_msg_id is not None:
                existing = await session.scalar(
                    select(DMFlowExecution.id).where(
                        DMFlowExecution.root_wa_message_id == root_msg_id
                    )
                )
                if existing is not None:
                    return None

            version = await session.get(DMFlowVersion, flow_version_id)
            if not version:
                raise ValueError("The published flow version no longer exists")
            flow = await session.get(DMFlow, version.flow_id)
            if not flow or flow.archived:
                raise ValueError("Archived flows cannot start DM flow executions")

            nodes, _outgoing = graph_indexes(version.graph)
            start = next((node for node in nodes.values() if node["type"] == "start"), None)
            if not start:
                raise ValueError("The published flow has no start entry")

            conversation = (
                await session.get(Conversation, conversation_id) if conversation_id else None
            )
            contact = None
            if conversation and conversation.contact_id:
                contact = await session.get(Contact, conversation.contact_id)
            if not contact:
                contact = await session.scalar(
                    select(Contact).where(Contact.phone.in_(phone_aliases(phone))).limit(1)
                )

            variables: dict[str, Any] = {
                "name": (
                    (contact.name if contact and contact.name else None)
                    or (conversation.display_name if conversation and conversation.display_name else None)
                    or ""
                ),
                "phone": phone,
                "company": (contact.company if contact and contact.company else "") or "",
                "email": (contact.email if contact and contact.email else "") or "",
                "city": (contact.city if contact and contact.city else "") or "",
                "lead_stage": (contact.lead_stage if contact and contact.lead_stage else "new"),
                "trigger_source": trigger_source,
            }
            if initial_variables:
                variables.update(json.loads(json.dumps(initial_variables, default=str)))

            execution = DMFlowExecution(
                flow_version_id=version.id,
                campaign_id=None,
                campaign_delivery_id=None,
                trigger_source=trigger_source,
                conversation_id=conversation_id,
                phone=phone,
                root_wa_message_id=root_msg_id,
                current_node_id=start["id"],
                status="processing_start",
                variables=variables,
                wake_at=now + FLOW_STEP_LEASE,
            )
            session.add(execution)
            event_details: dict[str, Any] = {"trigger_source": trigger_source}
            if root_msg_id:
                event_details["root_wa_message_id"] = root_msg_id
            if actor:
                event_details["actor"] = actor
            if initial_variables and initial_variables.get("matched_keyword"):
                event_details["matched_keyword"] = str(initial_variables["matched_keyword"])
            try:
                await session.flush()
                session.add(
                    DMFlowExecutionEvent(
                        execution_id=execution.id,
                        event_type="execution_started",
                        node_id=start["id"],
                        details=event_details,
                    )
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if root_msg_id is not None:
                    duplicate = await session.scalar(
                        select(DMFlowExecution.id).where(
                            DMFlowExecution.root_wa_message_id == root_msg_id
                        )
                    )
                    if duplicate is not None:
                        return None
                raise
            await session.refresh(execution)
            return {
                **as_dict(execution),
                "graph": version.graph,
                "flow_name": flow.name,
                "flow_version": version.version,
            }

    async def pause_active_dm_flows_for_conversation(
        self,
        conversation_id: int,
        phone: str = "",
        *,
        reason: str = "human_takeover",
    ) -> int:
        filters = [DMFlowExecution.phone.in_(phone_aliases(phone))] if phone else []
        if conversation_id:
            filters.append(DMFlowExecution.conversation_id == conversation_id)
        if not filters:
            return 0
        now = datetime.now(UTC)
        async with self.database.session_factory() as session, session.begin():
            active = list(
                (
                    await session.scalars(
                        select(DMFlowExecution)
                        .where(
                            DMFlowExecution.status.in_({"waiting_reply", "waiting_delay", "running"}),
                            or_(*filters),
                        )
                        .order_by(DMFlowExecution.id)
                        .with_for_update()
                    )
                ).all()
            )
            for execution in active:
                execution.status = "handed_off"
                execution.wake_at = None
                execution.completed_at = now
                session.add(
                    DMFlowExecutionEvent(
                        execution_id=execution.id,
                        event_type="paused_for_mobile_echo",
                        node_id=execution.current_node_id,
                        details={"reason": reason},
                    )
                )
            return len(active)
