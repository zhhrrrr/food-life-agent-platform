from typing import TypedDict

from app.memory.session_memory import SessionTurn
from app.core.config import get_settings
from app.trade.chain import TradeChain, query_results_payload
from app.trade.gateway_client import GatewayQueryResult, TradeGatewayClient
from app.trade.intent import TradeIntent
from app.trade.purchase import PurchaseReader, purchase_advice_summary


class TradeAgentInput(TypedDict, total=False):
    message: str
    authorization: str
    upstream_artifacts: dict[str, object]
    session_history: list[SessionTurn]
    trade_intent: dict[str, object]


class TradeReadUnavailable(ConnectionError):
    """A temporary gateway failure prevented this task from obtaining usable facts."""


def _require_available_facts(payload: dict[str, object]) -> dict[str, object]:
    if not payload.get("facts") and any(
        item.get("retryable") is True for item in payload.get("query_statuses", [])
    ):
        raise TradeReadUnavailable("Java Gateway read temporarily unavailable")
    return payload


def _purchase_reader() -> PurchaseReader:
    settings = get_settings()
    return PurchaseReader(TradeGatewayClient(settings), settings)


def trade_agent_node(state: TradeAgentInput) -> dict[str, object]:
    if state.get("trade_intent"):
        intent = TradeIntent.model_validate(state["trade_intent"])
        result = _purchase_reader().query(intent, state.get("authorization", ""))
        return _require_available_facts(query_results_payload([result]))
    result = TradeChain().run(
        state["message"],
        authorization=state.get("authorization", ""),
        upstream_artifacts=state.get("upstream_artifacts", {}),
        session_history=state.get("session_history", []),
    ).model_dump()
    return _require_available_facts(result)


def trade_advise_node(state: TradeAgentInput) -> dict[str, object]:
    intent = TradeIntent.model_validate(state["trade_intent"])
    data = _purchase_reader().advise(intent, state.get("authorization", ""))
    return _purchase_payload(data)


async def atrade_agent_node(state: TradeAgentInput) -> dict[str, object]:
    if state.get("trade_intent"):
        intent = TradeIntent.model_validate(state["trade_intent"])
        result = await _purchase_reader().aquery(intent, state.get("authorization", ""))
        return _require_available_facts(query_results_payload([result]))
    result = await TradeChain().arun(
        state["message"], authorization=state.get("authorization", ""),
        upstream_artifacts=state.get("upstream_artifacts", {}), session_history=state.get("session_history", []),
    )
    return _require_available_facts(result.model_dump())


async def atrade_advise_node(state: TradeAgentInput) -> dict[str, object]:
    intent = TradeIntent.model_validate(state["trade_intent"])
    data = await _purchase_reader().aadvise(intent, state.get("authorization", ""))
    return _purchase_payload(data)


def _purchase_payload(data: dict) -> dict[str, object]:
    facts = {name: GatewayQueryResult.model_validate(fact) for name, fact in data["facts"].items()}
    snapshot = facts.get("trade_get_package_snapshot")
    if snapshot is not None and not snapshot.has_data and snapshot.retryable:
        raise TradeReadUnavailable("Package snapshot temporarily unavailable")
    payload = _require_available_facts(query_results_payload(list(facts.values())))
    return {**payload, "response": purchase_advice_summary(data), "purchase_options": data["options"],
            "rag_mode": "trade_purchase_advice"}
