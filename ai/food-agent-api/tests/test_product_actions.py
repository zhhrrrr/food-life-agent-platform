import httpx
import pytest

from app.core.config import Settings
from app.memory.session_memory import SessionTurn
from app.orchestration.service import OrchestrationService
from app.trade.service import TradeWorkflowService


@pytest.fixture
def product_run(tmp_path, monkeypatch, request):
    settings = Settings(orchestration_checkpoint_path=str(tmp_path / "parent.sqlite"),
                        trade_checkpoint_path=str(tmp_path / "child.sqlite"))
    writes = []
    lose_review_response = getattr(request, "param", False)
    saved_review = {}
    review_lookups = 0

    def java_get(url, **kwargs):
        nonlocal review_lookups
        path = httpx.URL(url).path
        if path == "/api/favorites/shops":
            data = {"shops": [{"shopId": 7, "shopName": "小馆"}]}
        elif path == "/api/shop-homepage/7":
            data = {"shop": {"id": 7, "name": "小馆"}}
        elif path == "/api/trade/orders/42":
            data = {"order": {"orderStatus": "USED", "payAmount": 900}}
        elif path == "/api/reviews/my/order/42":
            assert kwargs["headers"]["authorization"] == "Bearer test"
            review_lookups += 1
            if lose_review_response == "race" and review_lookups == 1:
                return httpx.Response(200, json={"code": "404", "message": "review not found"})
            data = saved_review
        else:
            assert path == "/api/trade/orders/43"
            data = {"order": {"orderStatus": "PAID", "payAmount": 1200}}
        return httpx.Response(200, json={"code": "0000", "data": data})

    def java_post(url, *, json, headers, **kwargs):
        path = httpx.URL(url).path
        writes.append((path, json, headers["Idempotency-Key"]))
        data = {"/api/favorites/shops/7": {"shopId": 7, "favorite": True},
                "/api/reviews": {"reviewId": 1, "orderId": 42},
                "/api/trade/orders/43/use/local": {"orderId": 43, "orderStatus": "USED"}}[path]
        if path == "/api/reviews" and lose_review_response:
            if saved_review:
                return httpx.Response(200, json={"code": "400", "message": "order already reviewed"})
            saved_review.update(data, score=json["score"], content=json["content"])
            raise httpx.ReadTimeout("review stored before response was lost")
        return httpx.Response(200, json={"code": "0000", "data": data})

    monkeypatch.setattr(httpx, "get", java_get)
    monkeypatch.setattr(httpx, "post", java_post)
    child = TradeWorkflowService(settings)
    parent = OrchestrationService(settings, trade_service=child)

    def turn(message="", **kwargs):
        return parent.turn(user_id="17", authorization="Bearer test", session_id="s", message=message, **kwargs)

    try:
        yield turn, writes
    finally:
        parent.close()
        child.close()


@pytest.mark.parametrize(("message", "action", "path", "body"), [
    ("收藏店铺7", "favorite_shop", "/api/favorites/shops/7", None),
    ("评价订单42，评分5分，评价内容：份量足，不想取消订单", "review_order", "/api/reviews",
     {"orderId": 42, "score": 5, "content": "份量足，不想取消订单"}),
    ("核销订单43", "redeem_order", "/api/trade/orders/43/use/local", None),
])
def test_product_write_requires_confirmation_and_replays_receipt(product_run, message, action, path, body):
    turn, writes = product_run
    preview = turn(message)
    child = preview["trade"]
    assert child["action"] == action
    assert child["status"] == "awaiting_confirmation"
    assert writes == []
    approval = {"run_id": preview["run_id"], "task_id": preview["interrupt"]["task_id"],
                "request_id": "confirm", "approved": True,
                "confirmation_id": child["interrupt"]["confirmation_id"]}
    result = turn(**approval)
    assert result["trade"]["status"] == "completed"
    assert turn(**approval) == result
    assert [(endpoint, payload) for endpoint, payload, _ in writes] == [(path, body)]


def test_my_favorites_reads_signed_in_users_shops(product_run):
    turn, writes = product_run
    result = turn("查看我的收藏店铺")
    assert result["execution_status"] == "completed"
    assert "小馆" in result["response"]
    assert writes == []


def test_review_can_collect_explicit_score_and_text_without_switching_action(product_run):
    turn, writes = product_run
    draft = turn("评价订单42")
    assert draft["trade"]["interrupt"]["missing_fields"] == ["review_score", "review_content"]
    preview = turn("5分，内容：没有退款，体验很好", run_id=draft["run_id"], task_id=draft["interrupt"]["task_id"])
    assert preview["trade"]["action"] == "review_order"
    assert preview["trade"]["interrupt"]["preview"]["review_content"] == "没有退款，体验很好"
    assert writes == []


def test_review_keeps_the_original_text_when_resolving_a_previous_order(product_run):
    turn, writes = product_run
    history = [SessionTurn(user="看看订单42", assistant="订单42已核销", entity_groups=[
        {"entity_type": "order", "candidates": [{"id": "42", "label": "订单42"}]},
    ])]
    result = turn("评价这笔订单，评分5分，内容：总体不错，下次试试订单43的套餐", session_history=history)
    preview = result["trade"]["interrupt"]["preview"]
    assert preview["order_id"] == 42
    assert preview["review_content"] == "总体不错，下次试试订单43的套餐"
    assert writes == []


@pytest.mark.parametrize("message", ["帮我核销订单42还是订单43", "核销订单42，再核销订单43", "核销订单42先不要执行"])
def test_ambiguous_or_negated_product_request_does_not_prepare_a_write(product_run, message):
    turn, writes = product_run
    result = turn(message)
    assert result["interrupt"] is None
    assert writes == []


@pytest.mark.parametrize("product_run", [True, "race"], indirect=True)
def test_recover_review_checks_the_saved_rating_and_text_before_replaying_write(product_run):
    turn, writes = product_run
    preview = turn("评价订单42，评分5分，内容：体验很好")
    run_args = {"run_id": preview["run_id"], "task_id": preview["interrupt"]["task_id"]}
    pending = turn(**run_args, approved=True, confirmation_id=preview["trade"]["interrupt"]["confirmation_id"])
    assert pending["execution_status"] == "waiting_external"
    done = turn(**run_args, recover=True)
    assert done["execution_status"] == "completed"
    assert done["trade"]["result"]["data"]["reviewId"] == 1
    assert len({key for _, _, key in writes}) == 1
