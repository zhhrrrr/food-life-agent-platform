import asyncio

import httpx
import pytest
from starlette.testclient import TestClient

from app.core.config import Settings
from app.mcp.server import McpTradeAdapter, build_mcp_asgi_app, create_mcp_server
from app.tools.trade_tools import build_trade_tool_registry
from app.trade.gateway_client import GatewayQueryResult

EXPOSED = {
    "trade_get_package_snapshot", "trade_get_package_snapshots", "trade_list_coupon_templates",
    "trade_list_my_coupons", "trade_list_group_buy_teams", "trade_get_group_buy_team",
    "trade_list_my_group_buy_orders", "trade_get_order", "trade_list_my_orders",
    "trade_get_shop_homepage", "trade_list_favorite_shops", "trade_get_my_order_review",
    "trade_get_group_buy_activity", "trade_list_seckill_activities", "trade_get_seckill_activity",
}
INTERNAL_READS = {
    "trade_preview_normal_order", "trade_get_seckill_request", "trade_get_payment",
}
WRITES = {
    "trade_create_order", "trade_create_group_buy", "trade_submit_seckill", "trade_prepare_alipay",
    "trade_sync_payment", "trade_cancel_order", "trade_apply_refund", "trade_favorite_shop",
    "trade_review_order", "trade_redeem_order_local",
}
HTTP_HEADERS = {"accept": "application/json, text/event-stream", "x-mcp-internal-token": "internal-secret"}


class FakeGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    def get_package_snapshot(self, package_id: int) -> GatewayQueryResult:
        self.calls.append(("package", package_id))
        return GatewayQueryResult(
            capability="package_snapshot",
            status="success",
            data={"packageId": package_id, "stock": 8},
        )

    def list_orders(self, authorization: str, page_size: int = 10) -> GatewayQueryResult:
        self.calls.append(("orders", authorization, page_size))
        return GatewayQueryResult(
            capability="order_query",
            status="success",
            data={"orders": []},
        )


def _settings() -> Settings:
    return Settings(mcp_enabled=True, mcp_internal_token="internal-secret")


def test_mcp_adapter_requires_internal_token() -> None:
    gateway = FakeGateway()
    adapter = McpTradeAdapter(_settings(), gateway)  # type: ignore[arg-type]

    with pytest.raises(PermissionError, match="invalid MCP internal token"):
        adapter.execute(
            "trade_get_package_snapshot",
            {"package_id": 12},
            {},
        )

    assert gateway.calls == []


def test_mcp_adapter_reuses_native_tool_runtime() -> None:
    gateway = FakeGateway()
    adapter = McpTradeAdapter(_settings(), gateway)  # type: ignore[arg-type]

    result = adapter.execute(
        "trade_get_package_snapshot",
        {"package_id": 12},
        {"X-MCP-Internal-Token": "internal-secret"},
    )

    assert result["status"] == "success"
    assert result["data"] == {"packageId": 12, "stock": 8}
    assert gateway.calls == [("package", 12)]


def test_mcp_private_tool_also_requires_user_authorization() -> None:
    gateway = FakeGateway()
    adapter = McpTradeAdapter(_settings(), gateway)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="missing_authorization"):
        adapter.execute(
            "trade_list_my_orders",
            {},
            {"X-MCP-Internal-Token": "internal-secret"},
        )

    assert gateway.calls == []


def test_mcp_server_exposes_only_read_only_tool_schemas() -> None:
    gateway = FakeGateway()
    server = create_mcp_server(_settings(), gateway)  # type: ignore[arg-type]
    local_registry = build_trade_tool_registry(gateway)  # type: ignore[arg-type]

    tools = asyncio.run(server.list_tools())
    assert len(tools) == 15
    assert {tool.name for tool in tools} == EXPOSED
    assert {spec.name for spec in local_registry.select(risk="read")} == EXPOSED | INTERNAL_READS
    for tool in tools:
        spec = local_registry.get(tool.name)
        assert tool.input_schema == spec.args_schema.model_json_schema()
        assert tool.output_schema is not None
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert "ctx" not in tool.input_schema.get("properties", {})
        assert "authorization" not in tool.input_schema.get("properties", {})
        assert "internal_token" not in tool.input_schema.get("properties", {})


@pytest.mark.parametrize("name", sorted(INTERNAL_READS | WRITES))
def test_adapter_rejects_tools_outside_mcp_allowlist_before_executor(name, monkeypatch):
    adapter = McpTradeAdapter(_settings())

    def must_not_dispatch(*args, **kwargs):
        pytest.fail("a non-MCP tool reached the executor")

    monkeypatch.setattr(adapter.executor, "execute", must_not_dispatch)
    with pytest.raises(ValueError, match="tool rejected"):
        adapter.execute(name, {}, HTTP_HEADERS)


def _rpc(client, method, params=None, headers=HTTP_HEADERS):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/", json=body, headers=headers)


def _http_client(gateway=None):
    settings = _settings()
    server = create_mcp_server(settings, gateway)
    return TestClient(build_mcp_asgi_app(server, settings), base_url="http://localhost:8500")


@pytest.mark.parametrize("token", [None, "incorrect", "é"])
@pytest.mark.parametrize("method", ["tools/list", "tools/call"])
def test_mcp_http_requires_internal_token_for_discovery_and_calls(token, method):
    headers = {"accept": HTTP_HEADERS["accept"], "authorization": "Bearer user-session"}
    if token is not None:
        headers["x-mcp-internal-token"] = token.encode("utf-8")
    params = None if method == "tools/list" else {"name": "trade_get_package_snapshot", "arguments": {"package_id": 12}}
    with _http_client() as client:
        assert _rpc(client, method, params, headers=headers).status_code == 401


def test_authenticated_http_list_matches_selective_exposure():
    with _http_client() as client:
        response = _rpc(client, "tools/list")
    assert response.status_code == 200
    tools = response.json()["result"]["tools"]
    assert len(tools) == 15
    assert {tool["name"] for tool in tools} == EXPOSED


def test_mcp_http_still_enforces_allowed_hosts():
    with _http_client() as client:
        assert _rpc(client, "tools/list", headers={**HTTP_HEADERS, "host": "other.invalid"}).status_code == 421


@pytest.mark.parametrize(("name", "arguments", "path", "query"), [
    ("trade_get_shop_homepage", {"shop_id": 6}, "/api/shop-homepage/6", {}),
    ("trade_list_favorite_shops", {}, "/api/favorites/shops", {"pageSize": 20}),
    ("trade_get_my_order_review", {"order_id": 7}, "/api/reviews/my/order/7", {}),
    ("trade_get_group_buy_activity", {"package_id": 8}, "/api/trade/group-buy/activities/package/8", {}),
    ("trade_list_seckill_activities", {}, "/api/trade/seckill/activities", {"limit": 20}),
    ("trade_list_seckill_activities", {"package_id": 8, "limit": 50}, "/api/trade/seckill/activities", {"packageId": 8, "limit": 50}),
    ("trade_get_seckill_activity", {"activity_id": 9}, "/api/trade/seckill/activities/9", {}),
])
def test_new_mcp_tools_use_existing_java_rest_handlers(monkeypatch, name, arguments, path, query):
    requests = []

    async def respond(request):
        requests.append((request.url.path, request.headers["authorization"], dict(request.url.params)))
        assert "x-mcp-internal-token" not in request.headers
        return httpx.Response(200, json={"code": "0000", "data": {"verified": True}})

    def sync_get(*args, **kwargs):
        raise AssertionError("MCP used the blocking Java gateway transport")

    monkeypatch.setattr("app.trade.gateway_client.httpx.get", sync_get)
    monkeypatch.setattr("app.trade.gateway_client._new_gateway_client",
                        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    with _http_client() as client:
        response = _rpc(client, "tools/call", {"name": name, "arguments": arguments},
                        headers={**HTTP_HEADERS, "authorization": "Bearer user-session"})

    payload = response.json()["result"]
    assert payload["isError"] is False
    assert payload["structuredContent"]["data"] == {"verified": True}
    assert requests == [(path, "Bearer user-session", {key: str(value) for key, value in query.items()})]


@pytest.mark.parametrize(("name", "arguments"), [
    ("trade_get_package_snapshot", {"package_id": 0}),
    ("trade_get_package_snapshot", {"package_id": "5"}),
    ("trade_get_package_snapshot", {"package_id": True}),
    ("trade_get_package_snapshot", {"package_id": 5, "ctx": {}}),
    ("trade_get_package_snapshots", {"package_ids": "[1, 2]"}),
    ("trade_get_package_snapshots", {"package_ids": [1] * 51}),
    ("trade_get_group_buy_team", {"team_id": "wrong/team"}),
    ("trade_list_my_orders", {"page_size": 51}),
    ("trade_list_seckill_activities", {"limit": 0}),
    ("trade_list_seckill_activities", {"package_id": -1}),
    ("trade_list_favorite_shops", {"authorization": "Bearer body-token"}),
    ("trade_get_my_order_review", {"order_id": 10, "user_id": 1}),
    ("trade_get_payment", {"pay_order_no": "P-01"}),
    ("trade_create_order", {"package_id": 12, "quantity": 1}),
])
def test_mcp_http_rejects_invalid_fields_and_tools_before_network(monkeypatch, name, arguments):
    def must_not_call(*args, **kwargs):
        pytest.fail("invalid tool reached the Java Gateway")

    monkeypatch.setattr("app.trade.gateway_client.httpx.get", must_not_call)
    monkeypatch.setattr("app.trade.gateway_client._new_gateway_client",
                        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(must_not_call)))
    with _http_client() as client:
        response = _rpc(client, "tools/call", {"name": name, "arguments": arguments},
                        headers={**HTTP_HEADERS, "authorization": "Bearer user-session"})

    assert response.json()["result"]["isError"] is True


@pytest.mark.parametrize(("name", "arguments"), [
    ("trade_list_favorite_shops", {}),
    ("trade_get_my_order_review", {"order_id": 7}),
])
def test_new_personal_data_tools_require_separate_user_authorization(name, arguments, monkeypatch):
    def must_not_call(*args, **kwargs):
        pytest.fail("private tool reached the Java Gateway without user authorization")

    monkeypatch.setattr("app.trade.gateway_client.httpx.get", must_not_call)
    adapter = McpTradeAdapter(_settings())
    with pytest.raises(ValueError, match="missing_authorization"):
        adapter.execute(name, arguments, HTTP_HEADERS)
