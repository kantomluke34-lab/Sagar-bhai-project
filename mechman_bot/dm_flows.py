"""Validated campaign-specific WhatsApp DM flow contracts and execution helpers."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

NODE_TYPES = {
    "start",
    "reply_router",
    "wait_reply",
    "send_text",
    "send_buttons",
    "send_template",
    "condition",
    "delay",
    "update_contact",
    "handoff",
    "end",
}
TRIGGER_TYPES = ("campaign", "keyword", "first_inbound", "manual")
KEYWORD_MATCH_MODES = ("contains", "exact", "starts_with")
ENTRY_NODE_TYPES = {
    "send_text",
    "send_buttons",
    "send_template",
    "reply_router",
    "wait_reply",
    "condition",
    "update_contact",
    "delay",
    "handoff",
}
CAMPAIGN_ENTRY_NODE_TYPES = {"reply_router", "wait_reply"}
TERMINAL_NODE_TYPES = {"handoff", "end"}
CONTACT_FIELDS = {"name", "email", "company", "designation", "city", "lead_stage", "notes"}
VALID_LEAD_STAGES = {"new", "qualified", "proposal", "won", "lost"}
CONDITION_OPERATORS = {"equals", "not_equals", "contains", "exists"}
VARIABLE_PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")
SAVE_AS_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,39}$")
HUMAN_ESCAPE_KEYWORDS = frozenset({"human", "agent", "representative", "support", "talk to human"})


class FlowPosition(BaseModel):
    x: float = 0
    y: float = 0


class FlowNode(BaseModel):
    id: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    type: Literal[
        "start",
        "reply_router",
        "wait_reply",
        "send_text",
        "send_buttons",
        "send_template",
        "condition",
        "delay",
        "update_contact",
        "handoff",
        "end",
    ]
    position: FlowPosition = Field(default_factory=FlowPosition)
    config: dict[str, Any] = Field(default_factory=dict)


class FlowEdge(BaseModel):
    id: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    source: str = Field(min_length=1, max_length=80)
    target: str = Field(min_length=1, max_length=80)
    source_handle: str = Field(default="default", min_length=1, max_length=80)


class FlowGraph(BaseModel):
    nodes: list[FlowNode] = Field(min_length=2, max_length=100)
    edges: list[FlowEdge] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_graph(self) -> FlowGraph:
        node_ids = [node.id for node in self.nodes]
        edge_ids = [edge.id for edge in self.edges]
        if len(set(node_ids)) != len(node_ids):
            raise ValueError("Node IDs must be unique")
        if len(set(edge_ids)) != len(edge_ids):
            raise ValueError("Edge IDs must be unique")

        nodes = {node.id: node for node in self.nodes}
        starts = [node for node in self.nodes if node.type == "start"]
        ends = [node for node in self.nodes if node.type == "end"]
        if len(starts) != 1:
            raise ValueError("A flow requires exactly one campaign entry")
        if not ends:
            raise ValueError("A flow requires at least one end node")

        outgoing: dict[str, list[FlowEdge]] = {node.id: [] for node in self.nodes}
        incoming: dict[str, list[FlowEdge]] = {node.id: [] for node in self.nodes}
        for edge in self.edges:
            if edge.source not in nodes or edge.target not in nodes:
                raise ValueError(f"Edge {edge.id} references a missing node")
            if edge.source == edge.target:
                raise ValueError(f"Node {edge.source} cannot connect to itself")
            outgoing[edge.source].append(edge)
            incoming[edge.target].append(edge)

        start = starts[0]
        if incoming[start.id]:
            raise ValueError("The campaign entry cannot have incoming connections")
        start_edges = outgoing[start.id]
        if len(start_edges) != 1 or start_edges[0].source_handle != "default":
            raise ValueError("The campaign entry requires one default connection")
        entry_node = nodes[start_edges[0].target]
        start_trigger = str(start.config.get("trigger_type") or "").strip().lower()
        if start_trigger == "campaign":
            if entry_node.type not in CAMPAIGN_ENTRY_NODE_TYPES:
                raise ValueError("The campaign entry must wait for the recipient's reply")
        elif entry_node.type not in ENTRY_NODE_TYPES:
            raise ValueError("The campaign entry must wait for the recipient's reply")
        for node in self.nodes:
            if node.type in TERMINAL_NODE_TYPES and outgoing[node.id]:
                raise ValueError(f"{node.type.replace('_', ' ').title()} cannot have outgoing connections")
            if node.type not in TERMINAL_NODE_TYPES and not outgoing[node.id]:
                raise ValueError(f"{node.type.replace('_', ' ').title()} needs an outgoing connection")
            self._validate_node(node, outgoing[node.id])

        reachable: set[str] = set()
        pending = deque([start.id])
        while pending:
            current = pending.popleft()
            if current in reachable:
                continue
            reachable.add(current)
            pending.extend(edge.target for edge in outgoing[current])
        missing = set(node_ids) - reachable
        if missing:
            raise ValueError(f"Every node must be reachable; disconnected: {', '.join(sorted(missing))}")

        self._reject_cycles(start.id, outgoing)
        return self

    @staticmethod
    def _validate_node(node: FlowNode, edges: list[FlowEdge]) -> None:
        config = node.config
        handles = [edge.source_handle for edge in edges]
        if len(set(handles)) != len(handles):
            raise ValueError(f"Node {node.id} has duplicate branch connections")
        if node.type in {"start", "send_text", "send_template", "delay", "update_contact"}:
            if handles != ["default"]:
                raise ValueError(f"Node {node.id} requires one default connection")
        if node.type == "send_text":
            text = str(config.get("text", "")).strip()
            if not 1 <= len(text) <= 4096:
                raise ValueError("Send text nodes require a message of 1-4096 characters")
            FlowGraph._validate_fallback_template(config)
        elif node.type == "send_template":
            template_id = config.get("template_id")
            if not isinstance(template_id, int) or template_id < 1:
                raise ValueError("Send template nodes require an approved Meta template")
            params = config.get("parameters") or []
            if not isinstance(params, list) or len(params) > 10:
                raise ValueError("Template parameters must be a list of up to 10 values")
        elif node.type == "delay":
            minutes = config.get("minutes")
            if not isinstance(minutes, int) or not 1 <= minutes <= 10080:
                raise ValueError("Delay must be between 1 minute and 7 days")
        elif node.type in {"reply_router", "send_buttons"}:
            if node.type == "send_buttons":
                text = str(config.get("text", "")).strip()
                if not 1 <= len(text) <= 1024:
                    raise ValueError("Button messages require 1-1024 characters")
                FlowGraph._validate_fallback_template(config)
            choices = config.get("choices")
            if not isinstance(choices, list) or not 1 <= len(choices) <= 3:
                raise ValueError("Reply nodes require 1-3 choices")
            keys: set[str] = set()
            aliases: set[str] = set()
            for choice in choices:
                if not isinstance(choice, dict):
                    raise ValueError("Each reply choice must be an object")
                key = str(choice.get("key", "")).strip()
                label = str(choice.get("label", "")).strip()
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", key):
                    raise ValueError("Reply choice keys may use letters, numbers, underscores, and dashes")
                if key in keys:
                    raise ValueError("Reply choice keys must be unique")
                if not 1 <= len(label) <= 20:
                    raise ValueError("Reply choice labels require 1-20 characters")
                keys.add(key)
                values = choice.get("aliases") or [label]
                if not isinstance(values, list) or not values:
                    raise ValueError(f"Reply choice {label} requires at least one text alias")
                normalized_values = {
                    normalize_reply(value)
                    for value in [label, *(str(value) for value in values)]
                }
                if "" in normalized_values or normalized_values & aliases:
                    raise ValueError("Reply text aliases must be non-empty and unique")
                aliases.update(normalized_values)
            allowed = keys | {"fallback", "timeout"}
            if any(handle not in allowed for handle in handles):
                raise ValueError(f"Node {node.id} has an unknown reply branch")
            if not keys.issubset(set(handles)):
                raise ValueError(f"Node {node.id} needs a connection for every reply choice")
            FlowGraph._validate_save_as(config)
            FlowGraph._validate_retry_prompt(config)
            FlowGraph._validate_timeout(config, handles)
        elif node.type == "wait_reply":
            if "reply" not in handles:
                raise ValueError("Wait for reply needs a reply connection")
            if any(handle not in {"reply", "timeout"} for handle in handles):
                raise ValueError("Wait for reply only supports reply and timeout branches")
            FlowGraph._validate_save_as(config)
            FlowGraph._validate_timeout(config, handles)
        elif node.type == "condition":
            field = str(config.get("field", "")).strip()
            operator = str(config.get("operator", ""))
            if not field:
                raise ValueError("Condition nodes require a variable")
            if operator not in CONDITION_OPERATORS:
                raise ValueError("Condition nodes require a supported operator")
            if set(handles) != {"true", "false"}:
                raise ValueError("Condition nodes require true and false connections")
        elif node.type == "update_contact":
            field = str(config.get("field", ""))
            if field not in CONTACT_FIELDS:
                raise ValueError("Update contact uses an unsupported field")
            value = str(config.get("value", "")).strip()
            if not value:
                raise ValueError("Update contact requires a value")
            if (
                field == "lead_stage"
                and not VARIABLE_PATTERN.search(value)
                and value.lower() not in VALID_LEAD_STAGES
            ):
                raise ValueError(
                    f"Lead stage must be one of: {', '.join(sorted(VALID_LEAD_STAGES))}"
                )

    @staticmethod
    def _validate_save_as(config: dict[str, Any]) -> None:
        save_as = config.get("save_as")
        if save_as is None or str(save_as).strip() == "":
            return
        if not SAVE_AS_PATTERN.fullmatch(str(save_as).strip()):
            raise ValueError(
                "Captured variable names must start with a letter and use only letters, numbers, and underscores"
            )

    @staticmethod
    def _validate_retry_prompt(config: dict[str, Any]) -> None:
        prompt = config.get("retry_prompt")
        if prompt is not None and len(str(prompt)) > 1024:
            raise ValueError("Retry prompt is limited to 1024 characters")
        max_retries = config.get("max_retries")
        if max_retries is not None and (not isinstance(max_retries, int) or not 1 <= max_retries <= 5):
            raise ValueError("Max retries must be between 1 and 5")

    @staticmethod
    def _validate_fallback_template(config: dict[str, Any]) -> None:
        fallback_id = config.get("fallback_template_id")
        if fallback_id is None or fallback_id == "":
            return
        if not isinstance(fallback_id, int) or fallback_id < 1:
            raise ValueError("Fallback template must be a valid approved Meta template")
        params = config.get("fallback_parameters") or []
        if not isinstance(params, list) or len(params) > 10:
            raise ValueError("Fallback template parameters must be a list of up to 10 values")

    @staticmethod
    def _validate_timeout(config: dict[str, Any], handles: list[str]) -> None:
        timeout = config.get("timeout_minutes")
        if timeout is None:
            if "timeout" in handles:
                raise ValueError("A timeout branch requires timeout minutes")
            return
        if not isinstance(timeout, int) or not 1 <= timeout <= 10080:
            raise ValueError("Reply timeout must be between 1 minute and 7 days")
        if "timeout" not in handles:
            raise ValueError("Reply timeout requires a timeout connection")

    @staticmethod
    def _reject_cycles(start_id: str, outgoing: dict[str, list[FlowEdge]]) -> None:
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node_id: str) -> None:
            if node_id in visiting:
                raise ValueError("Flow cycles are not supported in this release")
            if node_id in visited:
                return
            visiting.add(node_id)
            for edge in outgoing[node_id]:
                visit(edge.target)
            visiting.remove(node_id)
            visited.add(node_id)

        visit(start_id)


def validate_trigger_config(
    trigger_type: str, trigger_config: dict[str, Any] | None = None
) -> dict[str, Any]:
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError(f"Trigger type must be one of: {', '.join(TRIGGER_TYPES)}")
    if trigger_config is None:
        cfg: dict[str, Any] = {}
    elif isinstance(trigger_config, dict):
        cfg = dict(trigger_config)
    else:
        raise ValueError("Trigger configuration must be an object")

    if trigger_type == "keyword":
        raw_keywords = cfg.get("keywords")
        if not isinstance(raw_keywords, list) or not 1 <= len(raw_keywords) <= 30:
            raise ValueError("Keyword triggers require 1 to 30 keywords")
        cleaned_keywords: list[str] = []
        for item in raw_keywords:
            if not isinstance(item, str):
                raise ValueError("Each keyword must be a string")
            trimmed = item.strip()
            if not 1 <= len(trimmed) <= 80:
                raise ValueError("Each keyword must be 1 to 80 characters")
            if not normalize_reply(trimmed):
                raise ValueError("Each keyword must contain letters or numbers")
            cleaned_keywords.append(trimmed)
        match_mode = str(cfg.get("match_mode") or "contains").strip().lower()
        if match_mode not in KEYWORD_MATCH_MODES:
            raise ValueError(
                f"Keyword match mode must be one of: {', '.join(KEYWORD_MATCH_MODES)}"
            )
        raw_cooldown = cfg.get("cooldown_minutes", 0)
        if raw_cooldown is None:
            cooldown_minutes = 0
        elif isinstance(raw_cooldown, bool) or not isinstance(raw_cooldown, int):
            raise ValueError("Keyword cooldown_minutes must be an integer between 0 and 10080")
        elif not 0 <= raw_cooldown <= 10080:
            raise ValueError("Keyword cooldown_minutes must be between 0 and 10080")
        else:
            cooldown_minutes = raw_cooldown
        return {
            "keywords": cleaned_keywords,
            "match_mode": match_mode,
            "cooldown_minutes": cooldown_minutes,
        }

    if trigger_type == "first_inbound":
        raw_cooldown = cfg.get("cooldown_minutes", 1440)
        if raw_cooldown is None:
            cooldown_minutes = 1440
        elif isinstance(raw_cooldown, bool) or not isinstance(raw_cooldown, int):
            raise ValueError(
                "First-inbound cooldown_minutes must be an integer between 0 and 43200"
            )
        elif not 0 <= raw_cooldown <= 43200:
            raise ValueError("First-inbound cooldown_minutes must be between 0 and 43200")
        else:
            cooldown_minutes = raw_cooldown
        return {"cooldown_minutes": cooldown_minutes}

    return cfg


def validate_flow_graph(
    graph: dict[str, Any] | FlowGraph, trigger_type: str = "campaign"
) -> dict[str, Any]:
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError(f"Trigger type must be one of: {', '.join(TRIGGER_TYPES)}")
    parsed = graph if isinstance(graph, FlowGraph) else FlowGraph.model_validate(graph)
    validated = parsed.model_dump(mode="json")
    nodes, outgoing = graph_indexes(validated)
    start = next(node for node in nodes.values() if node["type"] == "start")
    entry_target = edge_target(outgoing[start["id"]])
    entry_node = nodes.get(entry_target or "")
    if trigger_type == "campaign":
        if not entry_node or entry_node["type"] not in CAMPAIGN_ENTRY_NODE_TYPES:
            raise ValueError("The campaign entry must wait for the recipient's reply")
    elif not entry_node or entry_node["type"] not in ENTRY_NODE_TYPES:
        raise ValueError("The flow entry must connect to a valid action or reply node")
    return validated


class DMFlowCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    description: str = Field(default="", max_length=1000)
    trigger_type: Literal["campaign", "keyword", "first_inbound", "manual"] = "campaign"
    trigger_config: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=100, ge=1, le=1000)
    graph: FlowGraph

    @model_validator(mode="after")
    def validate_trigger_and_graph(self) -> DMFlowCreate:
        self.trigger_config = validate_trigger_config(self.trigger_type, self.trigger_config)
        validate_flow_graph(self.graph, trigger_type=self.trigger_type)
        return self


class DMFlowUpdate(DMFlowCreate):
    expected_version: int = Field(ge=1)


class DMFlowCommand(BaseModel):
    expected_version: int = Field(ge=1)


def normalize_reply(value: str) -> str:
    """Normalize human replies without making broad fuzzy matches."""
    value = value.casefold().strip()
    value = re.sub(r"^[\s\W_]+|[\s\W_]+$", "", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value)


def matches_keyword_trigger(text: str, trigger_config: dict[str, Any]) -> str | None:
    """Match an inbound message against a keyword trigger configuration."""
    normalized_text = normalize_reply(text or "")
    if not normalized_text or not isinstance(trigger_config, dict):
        return None
    keywords = trigger_config.get("keywords") or []
    if not isinstance(keywords, list):
        return None
    match_mode = str(trigger_config.get("match_mode") or "contains").strip().lower()
    if match_mode not in KEYWORD_MATCH_MODES:
        return None
    for raw_keyword in keywords:
        if not isinstance(raw_keyword, str):
            continue
        keyword = raw_keyword.strip()
        normalized_kw = normalize_reply(keyword)
        if not normalized_kw:
            continue
        if match_mode == "exact" and normalized_text == normalized_kw:
            return keyword
        if match_mode == "starts_with" and normalized_text.startswith(normalized_kw):
            return keyword
        if match_mode == "contains" and normalized_kw in normalized_text:
            return keyword
    return None


def graph_checksum(graph: dict[str, Any]) -> str:
    canonical = json.dumps(graph, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def graph_indexes(graph: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    nodes = {str(node["id"]): node for node in graph["nodes"]}
    outgoing: dict[str, list[dict[str, Any]]] = {node_id: [] for node_id in nodes}
    for edge in graph["edges"]:
        outgoing[str(edge["source"])].append(edge)
    return nodes, outgoing


def edge_target(edges: list[dict[str, Any]], handle: str = "default") -> str | None:
    for edge in edges:
        if str(edge.get("source_handle", "default")) == handle:
            return str(edge["target"])
    return None


def campaign_entry_choices(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Return reply choices that directly follow the campaign entry."""
    nodes, outgoing = graph_indexes(graph)
    start = next((node for node in nodes.values() if node["type"] == "start"), None)
    if not start:
        return []
    target = edge_target(outgoing[start["id"]])
    node = nodes.get(target or "")
    if not node or node["type"] != "reply_router":
        return []
    return list(node.get("config", {}).get("choices") or [])


def render_flow_text(template: str, variables: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        current: Any = variables
        for part in match.group(1).split("."):
            if not isinstance(current, dict) or part not in current:
                return ""
            current = current[part]
        return str(current if current is not None else "")

    return VARIABLE_PATTERN.sub(replace, template)


def choice_for_reply(node: dict[str, Any], text: str, payload: str | None) -> str | None:
    choices = node.get("config", {}).get("choices") or []
    if payload:
        payload_key = payload.rsplit(":", 1)[-1]
        if any(str(choice.get("key")) == payload_key for choice in choices):
            return payload_key
    normalized = normalize_reply(text)
    for choice in choices:
        aliases = [choice.get("label", ""), *(choice.get("aliases") or [])]
        if normalized in {normalize_reply(str(alias)) for alias in aliases}:
            return str(choice["key"])
    return None


def simulate_flow(
    graph: dict[str, Any],
    replies: list[str] | None = None,
    initial_variables: dict[str, Any] | None = None,
    *,
    trigger_type: str | None = None,
) -> dict[str, Any]:
    """Dry-run a DM flow graph without sending WhatsApp messages or touching the database."""
    if trigger_type is not None:
        validated = validate_flow_graph(graph, trigger_type=trigger_type)
    else:
        validated = FlowGraph.model_validate(graph).model_dump(mode="json")
    nodes, outgoing = graph_indexes(validated)
    start = next(node for node in nodes.values() if node["type"] == "start")
    entry_node = nodes.get(edge_target(outgoing[start["id"]]) or "")
    effective_trigger = (
        trigger_type
        or str((start.get("config") or {}).get("trigger_type") or "").strip().lower()
        or (
            "campaign"
            if entry_node and entry_node["type"] in CAMPAIGN_ENTRY_NODE_TYPES
            else "manual"
        )
    )
    variables: dict[str, Any] = {
        "name": "Asha Patel",
        "phone": "919876543210",
        "company": "Mechman Demo",
        **(initial_variables or {}),
    }
    queue = deque(replies or [])
    steps: list[dict[str, Any]] = []
    sent_buttons_nodes: set[str] = set()
    node_id = str(start["id"])
    status = "running"

    def eval_condition(config: dict[str, Any]) -> bool:
        current: Any = variables
        for part in str(config["field"]).split("."):
            current = current.get(part) if isinstance(current, dict) else None
        operator = str(config["operator"])
        expected = config.get("value")
        if operator == "exists":
            return current is not None and current != ""
        if operator == "equals":
            return str(current or "").casefold() == str(expected or "").casefold()
        if operator == "not_equals":
            return str(current or "").casefold() != str(expected or "").casefold()
        if operator == "contains":
            return str(expected or "").casefold() in str(current or "").casefold()
        return False

    for _ in range(100):
        node = nodes[node_id]
        ntype = node["type"]
        config = node.get("config") or {}
        edges = outgoing[node_id]
        if ntype == "start":
            start_summary = {
                "campaign": "Campaign accepted by Meta",
                "keyword": "Keyword trigger matched",
                "first_inbound": "First inbound message received",
                "manual": "Flow started manually",
            }.get(effective_trigger, "Flow started")
            steps.append({"node_id": node_id, "type": ntype, "summary": start_summary})
            node_id = str(edge_target(edges))
        elif ntype == "send_text":
            rendered = render_flow_text(str(config["text"]), variables).strip()
            steps.append({"node_id": node_id, "type": ntype, "message": rendered})
            node_id = str(edge_target(edges))
        elif ntype == "send_template":
            params = [render_flow_text(str(p), variables).strip() for p in config.get("parameters") or []]
            steps.append({
                "node_id": node_id,
                "type": ntype,
                "template_id": config.get("template_id"),
                "parameters": params,
            })
            node_id = str(edge_target(edges))
        elif ntype in {"reply_router", "send_buttons", "wait_reply"}:
            if ntype == "send_buttons" and node_id not in sent_buttons_nodes:
                sent_buttons_nodes.add(node_id)
                rendered = render_flow_text(str(config["text"]), variables).strip()
                steps.append({
                    "node_id": node_id,
                    "type": ntype,
                    "message": rendered,
                    "buttons": [c.get("label") for c in config.get("choices") or []],
                })
            if not queue:
                status = "waiting_reply"
                steps.append({"node_id": node_id, "type": "waiting_reply", "summary": "Waiting for customer reply"})
                break
            reply_text = str(queue.popleft())
            if reply_text == "__timeout__":
                target = edge_target(edges, "timeout")
                steps.append({"node_id": node_id, "type": "timeout", "summary": "No reply timeout fired"})
                if not target:
                    status = "expired"
                    break
                node_id = target
                continue
            if ntype == "wait_reply":
                variables["last_reply"] = reply_text
                if config.get("save_as"):
                    variables[str(config["save_as"]).strip()] = reply_text
                steps.append({"node_id": node_id, "type": "customer_reply", "text": reply_text, "branch": "reply"})
                node_id = str(edge_target(edges, "reply"))
            else:
                choice = choice_for_reply(node, reply_text, None)
                if not choice and normalize_reply(reply_text) in HUMAN_ESCAPE_KEYWORDS:
                    status = "handed_off"
                    steps.append({"node_id": node_id, "type": "handoff", "summary": f"Escape keyword '{reply_text}' -> human takeover"})
                    break
                target = edge_target(edges, choice) if choice else edge_target(edges, "fallback")
                if not target:
                    steps.append({
                        "node_id": node_id,
                        "type": "reply_unmatched",
                        "text": reply_text,
                        "retry_prompt": config.get("retry_prompt"),
                    })
                    status = "waiting_reply"
                    continue
                variables["last_reply"] = reply_text
                variables["last_reply_choice"] = choice or "fallback"
                if config.get("save_as"):
                    variables[str(config["save_as"]).strip()] = choice or reply_text
                steps.append({
                    "node_id": node_id,
                    "type": "customer_reply",
                    "text": reply_text,
                    "branch": choice or "fallback",
                })
                node_id = target
        elif ntype == "condition":
            matched = eval_condition(config)
            steps.append({"node_id": node_id, "type": ntype, "matched": matched, "branch": "true" if matched else "false"})
            node_id = str(edge_target(edges, "true" if matched else "false"))
        elif ntype == "delay":
            steps.append({"node_id": node_id, "type": ntype, "summary": f"Waits {config.get('minutes')} min"})
            node_id = str(edge_target(edges))
        elif ntype == "update_contact":
            rendered = render_flow_text(str(config["value"]), variables).strip()
            variables[str(config["field"])] = rendered
            steps.append({"node_id": node_id, "type": ntype, "field": config["field"], "value": rendered})
            node_id = str(edge_target(edges))
        elif ntype == "handoff":
            status = "handed_off"
            steps.append({"node_id": node_id, "type": ntype, "summary": str(config.get("reason") or "Handed off to human")})
            break
        elif ntype == "end":
            status = "completed"
            steps.append({"node_id": node_id, "type": ntype, "summary": "Flow completed"})
            break

    return {
        "status": status,
        "current_node_id": node_id,
        "variables": variables,
        "steps": steps,
    }


def default_graph() -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "start", "type": "start", "position": {"x": 80, "y": 80}, "config": {}},
            {
                "id": "reply",
                "type": "reply_router",
                "position": {"x": 80, "y": 240},
                "config": {
                    "choices": [
                        {"key": "yes", "label": "Yes", "aliases": ["yes", "y"]},
                        {"key": "no", "label": "No", "aliases": ["no", "n"]},
                    ]
                },
            },
            {"id": "yes_end", "type": "end", "position": {"x": -40, "y": 430}, "config": {}},
            {"id": "no_end", "type": "end", "position": {"x": 210, "y": 430}, "config": {}},
        ],
        "edges": [
            {"id": "start_reply", "source": "start", "target": "reply", "source_handle": "default"},
            {"id": "reply_yes", "source": "reply", "target": "yes_end", "source_handle": "yes"},
            {"id": "reply_no", "source": "reply", "target": "no_end", "source_handle": "no"},
        ],
    }
