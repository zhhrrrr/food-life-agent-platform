"""Developer-defined read-only DAGs used by the semantic planning path."""

from dataclasses import dataclass
from uuid import uuid4

from app.graph.route_examples import SemanticIntent
from app.orchestration.models import AgentName, AgentTask, ExecutionPlan, TRADE_WORKFLOW_CAPABILITIES
from app.orchestration.registry import resolve_capability
from app.orchestration.validator import PlanValidationError
from app.trade.intent import TradeIntent


@dataclass(frozen=True, slots=True)
class TaskTemplate:
    id: str
    agent: AgentName
    capability: str
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PlanTemplate:
    semantic_capabilities: frozenset[str]
    tasks: tuple[TaskTemplate, ...]


# A new embedding example does not automatically authorize a path through a DAG.
PLAN_TEMPLATES: dict[SemanticIntent, PlanTemplate] = {
    "recommend": PlanTemplate(
        frozenset({"shop_recommendation", "package_recommendation", "cuisine_filter", "budget_filter",
                   "scene_recommendation", "review_semantic_search", "shop_comparison"}),
        (TaskTemplate("recommend_task", "recommend", "recommend.run"),),
    ),
    "support": PlanTemplate(
        frozenset({"refund_rule", "group_buy_rule", "payment_rule", "order_status_explanation",
                   "coupon_rule", "platform_faq"}),
        (TaskTemplate("support_task", "support", "support.run"),),
    ),
    "trade": PlanTemplate(
        frozenset({"price_query", "stock_query", "coupon_query", "group_buy_query", "order_query"}),
        (TaskTemplate("trade_task", "trade", "trade.query"),),
    ),
}


def instantiate_plan_template(
    intent: SemanticIntent,
    semantic_capability: str,
    objective: str,
    confidence: float,
    *,
    trade_query: TradeIntent | None = None,
) -> ExecutionPlan | None:
    template = PLAN_TEMPLATES.get(intent)
    if template is None or semantic_capability not in template.semantic_capabilities:
        return None

    tasks = []
    for node in template.tasks:
        if (node.capability in TRADE_WORKFLOW_CAPABILITIES
                or resolve_capability(node.capability).execution != "read"):
            raise PlanValidationError("semantic plan templates can only contain read capabilities")
        tasks.append(AgentTask(
            id=node.id,
            agent=node.agent,
            capability=node.capability,
            objective=objective,
            depends_on=list(node.depends_on),
            trade_intent=trade_query if node.capability == "trade.query" else None,
        ))
    return ExecutionPlan(
        run_id=uuid4().hex,
        goal=objective,
        tasks=tasks,
        confidence=confidence,
        reason=f"matched the {intent} plan template",
        source="semantic",
    )
