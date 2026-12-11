import asyncio
import json

import httpx
import pytest

from app.core.config import Settings
from app.tools.models import ToolCall, ToolContext
from app.tools.executor import ToolExecutor
from app.trade.actions import TradeActionClient, build_action_registry
from app.trade.gateway_client import TradeGatewayClient, gateway_http_client
from app.trade.purchase import PurchaseReader


def test_purchase_reads_overlap_on_async_transport():
    async def run():
        both_started = asyncio.Event()
        paths = set()

        async def respond(request):
            paths.add(request.url.path)
            if len(paths) == 2:
                both_started.set()
            await both_started.wait()
            return httpx.Response(200, json={"code": "0000", "data": {"live": True}})

        settings = Settings(tool_budget_seconds=1, tool_read_max_attempts=1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            purchase = PurchaseReader(TradeGatewayClient(settings, async_client=client), settings)
            results = await purchase.aread_many([
                ("trade_get_package_snapshot", {"package_id": 42}),
                ("trade_get_group_buy_activity", {"package_id": 42}),
            ], "Bearer user")

        assert all(result.data == {"live": True} for result in results.values())
        assert paths == {"/api/package/trade-snapshot/42", "/api/trade/group-buy/activities/package/42"}

    asyncio.run(run())


@pytest.mark.parametrize("status_code", [None, 408])
def test_async_write_requires_exact_approval_and_retains_idempotency_after_timeout(status_code):
    async def run():
        sent = []

        async def respond(request):
            sent.append(request)
            if status_code is not None:
                return httpx.Response(status_code)
            raise httpx.ReadTimeout("response lost", request=request)

        settings = Settings(tool_read_max_attempts=3)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            executor = ToolExecutor(build_action_registry(TradeActionClient(settings, async_client=client)), settings=settings)
            call = ToolCall(name="trade_create_order", arguments={"package_id": 42, "quantity": 1})
            unconfirmed = ToolContext(allowed_tool_names={call.name}, authorization="Bearer user",
                                      operation_id="existing-operation")
            approved = unconfirmed.model_copy(update={"approved_call": call})
            rejected = (await executor.aexecute([call], unconfirmed))[0]
            result = (await executor.aexecute([call], approved))[0]

        assert rejected.error_code == "TOOL_APPROVAL_REQUIRED"
        assert result.succeeded and result.result.status == "uncertain"
        assert result.attempts == len(sent) == 1
        assert sent[0].headers["authorization"] == "Bearer user"
        assert sent[0].headers["idempotency-key"] == "existing-operation"
        assert json.loads(sent[0].content)["requestId"] == "existing-operation"

    asyncio.run(run())


def test_gateway_pool_does_not_forward_cookies_between_users(monkeypatch):
    async def run():
        sent = []

        async def respond(request):
            sent.append(request)
            return httpx.Response(200, headers={"Set-Cookie": "session=previous-user; Path=/"},
                                  json={"code": "0000", "data": {}})

        constructor = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient",
                            lambda **options: constructor(**options, transport=httpx.MockTransport(respond)))
        settings = Settings()
        async with gateway_http_client(settings) as pool:
            gateway = TradeGatewayClient(settings)
            await gateway.aget_order(1, "Bearer first")
            await gateway.aget_order(2, "Bearer second")

        assert pool.is_closed
        assert [request.headers["Authorization"] for request in sent] == ["Bearer first", "Bearer second"]
        assert all("Cookie" not in request.headers for request in sent)

    asyncio.run(run())


def test_purchase_batch_respects_single_tool_slot_without_losing_reads():
    async def run():
        active = 0
        peak = 0

        async def respond(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0)
                return httpx.Response(200, json={"code": "0000", "data": {"live": True}})
            finally:
                active -= 1

        settings = Settings(tool_max_concurrent_calls=1, tool_read_max_attempts=1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            purchase = PurchaseReader(TradeGatewayClient(settings, async_client=client), settings)
            results = await purchase.aread_many([
                ("trade_get_package_snapshot", {"package_id": 42}),
                ("trade_get_group_buy_activity", {"package_id": 42}),
            ], "Bearer user")

        assert all(result.has_data for result in results.values())
        assert peak == 1

    asyncio.run(run())
