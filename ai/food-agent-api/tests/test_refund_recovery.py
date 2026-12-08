from contextlib import contextmanager
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import HTTPException

from app.core.config import Settings
from app.orchestration.models import AgentTask, ExecutionPlan
from app.orchestration.service import OrchestrationService
from app.trade.intent import TradeIntent
from app.trade.service import TradeWorkflowService


@contextmanager
def agent_runtime(settings, *, planner=None):
    child = TradeWorkflowService(settings)
    parent = OrchestrationService(settings, trade_service=child, planner=planner)
    try:
        yield parent
    finally:
        parent.close()
        child.close()


@pytest.fixture
def refund_gateway(tmp_path, monkeypatch):
    order = {"orderId": 42, "orderStatus": "PAID", "payAmount": 3600}
    posts = []
    rejections = []

    def get(url, **kwargs):
        assert urlsplit(url).path == "/api/trade/orders/42"
        assert kwargs["headers"]["authorization"] == "Bearer user-token"
        return httpx.Response(200, json={"code": "0000", "data": order})

    def post(url, **kwargs):
        assert urlsplit(url).path == "/api/trade/orders/42/refund/apply"
        assert kwargs["headers"]["Authorization"] == "Bearer user-token"
        assert kwargs["json"] == {
            "source": "FOOD_LIFE_AGENT", "channel": "ALIPAY_SANDBOX", "refundReason": "行程变化",
        }
        posts.append(kwargs["headers"]["Idempotency-Key"])
        message = rejections.pop(0)
        return httpx.Response(200, json={"code": "400", "message": message, "data": None})

    monkeypatch.setattr("app.trade.gateway_client.httpx.get", get)
    monkeypatch.setattr("app.trade.actions.httpx.post", post)
    settings = Settings(
        llm_router_enabled=False,
        trade_checkpoint_path=str(tmp_path / "trade.sqlite"),
        orchestration_checkpoint_path=str(tmp_path / "agent.sqlite"),
    )
    return settings, order, posts, rejections


def turn(parent, request_id, *, previous=None, **kwargs):
    if previous:
        kwargs.update(run_id=previous["run_id"], task_id=previous["interrupt"]["task_id"])
    return parent.turn(
        user_id="7", authorization="Bearer user-token", session_id="refund-session",
        request_id=request_id, **kwargs,
    )


def confirm_refund(parent):
    parameters = turn(parent, "start", message="申请退款订单42")
    preview = turn(parent, "reason", previous=parameters, message="退款原因：行程变化")
    assert preview["trade"]["interrupt"]["preview"]["order_status"] == "PAID"
    return turn(
        parent, "confirm", previous=preview, approved=True,
        confirmation_id=preview["trade"]["interrupt"]["confirmation_id"],
    )


@pytest.mark.parametrize("first_response", [
    "refund order processing; retry later",
    "refund request created concurrently; retry",
])
def test_refund_in_progress_survives_restart_and_reconciles_same_operation(refund_gateway, first_response):
    settings, order, posts, rejections = refund_gateway
    rejections.extend([first_response, "refund order processing; retry later"])

    with agent_runtime(settings) as parent:
        pending = confirm_refund(parent)
        assert pending["execution_status"] == "waiting_external"
        assert pending["trade"]["status"] == "uncertain"
        assert len(posts) == 1 and posts[0]

    with agent_runtime(settings) as parent:
        restored = parent.view("7", pending["run_id"], "refund-session")
        assert restored["trade"]["thread_id"] == pending["trade"]["thread_id"]
        with pytest.raises(HTTPException) as error:
            turn(parent, "new-input", previous=restored, message="再次申请退款")
        assert error.value.status_code == 409
        assert len(posts) == 1

        pending = turn(parent, "recover-processing", previous=restored, recover=True)
        assert pending["execution_status"] == "waiting_external"
        assert len(posts) == 2 and posts[0] == posts[1]

        # The Java journal completes the original refund while the agent is waiting.
        order["orderStatus"] = "REFUNDED"
        completed = turn(parent, "recover-completed", previous=pending, recover=True)
        assert completed["execution_status"] == "completed"
        assert completed["trade"]["result"]["data"]["orderStatus"] == "REFUNDED"
        assert completed["trade"]["result"]["data"]["reconciled"] is True
        assert turn(parent, "recover-completed", previous=pending, recover=True) == completed
        assert len(posts) == 2


def test_refund_definitive_business_rejection_finishes_workflow(refund_gateway):
    settings, _, posts, rejections = refund_gateway
    rejections.append("order status can not refund")

    with agent_runtime(settings) as parent:
        rejected = confirm_refund(parent)
        assert rejected["trade"]["status"] == "failed"
        assert rejected["execution_status"] in {"failed", "partial"}
        assert parent.view("7", rejected["run_id"], "refund-session")["interrupt"] is None
        assert len(posts) == 1


def test_legacy_refund_failure_can_be_reconciled_without_reopening_dependent_tasks(refund_gateway, monkeypatch):
    settings, order, posts, rejections = refund_gateway
    rejections.extend(["refund order processing; retry later"] * 2)

    class RefundPlan:
        def plan(self, message, history=None):
            return ExecutionPlan(run_id="refund-plan", goal=message, confidence=1, source="rules", reason="Fixed refund plan", tasks=[
                AgentTask(id="refund", agent="trade", capability="trade.workflow", objective=message,
                          trade_intent=TradeIntent(action="refund", order_id=42)),
                AgentTask(id="cancel", agent="trade", capability="trade.workflow", objective="取消订单43",
                          depends_on=["refund"], trade_intent=TradeIntent(action="cancel", order_id=43)),
            ])

    plan = RefundPlan()
    with monkeypatch.context() as legacy:
        legacy.setattr("app.trade.actions.REFUND_RECOVERABLE_REJECTIONS", frozenset())
        with agent_runtime(settings, planner=plan) as parent:
            failed = confirm_refund(parent)
            assert failed["execution_status"] == "failed"
            assert failed["trade"]["result"]["message"] == "refund order processing; retry later"

    with agent_runtime(settings, planner=plan) as parent:
        restored = parent.view("7", failed["run_id"], "refund-session")
        assert restored["execution_status"] == "waiting_external"
        assert restored["interrupt"]["task_id"] == "refund"
        with pytest.raises(HTTPException) as error:
            turn(parent, "legacy-repeat-approval", previous=restored, recover=True, approved=True)
        assert error.value.status_code == 409
        assert len(posts) == 1

        pending = turn(parent, "legacy-recover-processing", previous=restored, recover=True)
        assert pending["trade"]["status"] == "uncertain"
        assert len(posts) == 2 and posts[0] == posts[1]

    order["orderStatus"] = "REFUNDED"
    with agent_runtime(settings, planner=plan) as parent:
        completed = turn(parent, "legacy-recover-completed", previous=pending, recover=True)
        assert completed["trade"]["status"] == "completed"
        assert completed["trade"]["result"]["data"]["orderStatus"] == "REFUNDED"
        assert {item["task_id"]: item["status"] for item in completed["task_statuses"]} == {
            "refund": "succeeded", "cancel": "skipped",
        }
        assert len(posts) == 2
