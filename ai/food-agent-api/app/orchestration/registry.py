from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.agents.general_agent import ageneral_agent_node, general_agent_node
from app.agents.recommend_agent import arecommend_agent_node, recommend_agent_node
from app.agents.support_agent import asupport_agent_node, support_agent_node
from app.agents.trade_agent import atrade_advise_node, atrade_agent_node, trade_agent_node, trade_advise_node
from app.orchestration.models import AgentName

Worker = Callable[[dict[str, object]], dict[str, object]]


@dataclass(frozen=True)
class CapabilitySpec:
    agent: AgentName
    handler: Worker
    execution: str = "read"
    ahandler: Callable[[dict[str, object]], Awaitable[dict[str, object]]] | None = None


def controlled_trade_node(state: dict[str, object]) -> dict[str, object]:
    raise RuntimeError("trade.workflow requires the persistent coordinator")


CAPABILITY_REGISTRY: dict[str, CapabilitySpec] = {
    "recommend.run": CapabilitySpec("recommend", recommend_agent_node, ahandler=arecommend_agent_node),
    "support.run": CapabilitySpec("support", support_agent_node, ahandler=asupport_agent_node),
    "trade.query": CapabilitySpec("trade", trade_agent_node, ahandler=atrade_agent_node),
    "trade.advise": CapabilitySpec("trade", trade_advise_node, ahandler=atrade_advise_node),
    "trade.workflow": CapabilitySpec("trade", controlled_trade_node, execution="workflow"),
    "trade.product": CapabilitySpec("trade", controlled_trade_node, execution="workflow"),
    "general.respond": CapabilitySpec("general", general_agent_node, ahandler=ageneral_agent_node),
}


DEFAULT_CAPABILITY: dict[AgentName, str] = {
    "recommend": "recommend.run",
    "support": "support.run",
    "trade": "trade.query",
    "general": "general.respond",
}


def resolve_capability(capability: str) -> CapabilitySpec:
    try:
        return CAPABILITY_REGISTRY[capability]
    except KeyError as exc:
        raise ValueError(f"unsupported capability: {capability}") from exc
