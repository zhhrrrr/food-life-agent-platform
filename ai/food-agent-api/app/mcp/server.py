from __future__ import annotations

import hmac
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from inspect import Parameter, Signature
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, InputRequiredResult, Tool as MCPTool, ToolAnnotations
from pydantic import ValidationError
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings
from app.tools.budget import tool_budgeted
from app.tools.executor import ToolExecutor
from app.tools.models import ToolCall, ToolContext, ToolExecution, ToolSpec
from app.tools.trade_tools import build_trade_tool_registry
from app.trade.gateway_client import GatewayQueryResult, TradeGatewayClient, gateway_http_client

INTERNAL_TOKEN_HEADER = "x-mcp-internal-token"
MCP_EXPOSED_TOOL_NAMES = frozenset({
    "trade_get_package_snapshot",
    "trade_get_package_snapshots",
    "trade_list_coupon_templates",
    "trade_list_my_coupons",
    "trade_list_group_buy_teams",
    "trade_get_group_buy_team",
    "trade_list_my_group_buy_orders",
    "trade_get_order",
    "trade_list_my_orders",
    "trade_get_shop_homepage",
    "trade_list_favorite_shops",
    "trade_get_my_order_review",
    "trade_get_group_buy_activity",
    "trade_list_seckill_activities",
    "trade_get_seckill_activity",
})
MCP_SCOPE_ERROR = "tool rejected: outside MCP read scope"
READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _has_internal_token(headers: Mapping[str, str], expected: str) -> bool:
    supplied = headers.get(INTERNAL_TOKEN_HEADER, "")
    return bool(expected.strip()) and hmac.compare_digest(supplied.encode(), expected.encode())


class McpTradeAdapter:
    def __init__(
        self,
        settings: Settings,
        gateway_client: TradeGatewayClient | None = None,
    ) -> None:
        if not settings.mcp_internal_token.strip():
            raise ValueError("MCP_INTERNAL_TOKEN is required when MCP is enabled")
        self.settings = settings
        self.registry = build_trade_tool_registry(
            gateway_client or TradeGatewayClient(settings=settings)
        )
        self.executor = ToolExecutor(self.registry, max_calls=1, settings=settings)

    def exposed_spec(self, name: str) -> ToolSpec | None:
        spec = self.registry.get(name)
        if name in MCP_EXPOSED_TOOL_NAMES and spec is not None and spec.risk == "read":
            return spec
        return None

    @tool_budgeted
    def execute(
        self,
        name: str,
        arguments: dict[str, object],
        headers: Mapping[str, str] | None,
    ) -> dict[str, Any]:
        call, context = self._authorize(name, arguments, headers)
        return self._serialize(self.executor.execute([call], context)[0])

    @tool_budgeted
    async def aexecute(
        self,
        name: str,
        arguments: dict[str, object],
        headers: Mapping[str, str] | None,
    ) -> dict[str, Any]:
        call, context = self._authorize(name, arguments, headers)
        executions = await self.executor.aexecute([call], context)
        return self._serialize(executions[0])

    def _authorize(
        self, name: str, arguments: dict[str, object], headers: Mapping[str, str] | None,
    ) -> tuple[ToolCall, ToolContext]:
        normalized_headers = {
            str(key).lower(): str(value) for key, value in (headers or {}).items()
        }
        if not _has_internal_token(normalized_headers, self.settings.mcp_internal_token):
            raise PermissionError("invalid MCP internal token")
        if self.exposed_spec(name) is None:
            raise ValueError(MCP_SCOPE_ERROR)

        return ToolCall(name=name, arguments=arguments), ToolContext(
            authorization=normalized_headers.get("authorization", ""),
            allowed_tool_names=MCP_EXPOSED_TOOL_NAMES,
        )

    @staticmethod
    def _serialize(execution: ToolExecution) -> dict[str, Any]:
        if not execution.succeeded:
            raise ValueError(f"tool rejected: {execution.status}")
        if not isinstance(execution.result, GatewayQueryResult):
            raise TypeError("tool returned an invalid result")
        return execution.result.model_dump(mode="json")


class McpTradeServer(MCPServer):
    def __init__(self, adapter: McpTradeAdapter) -> None:
        self.adapter = adapter
        super().__init__(
            name="food-life-trade-tools",
            description="Authenticated read-only tools for Food Life trade facts.",
            version=adapter.settings.app_version,
        )

    async def list_tools(self) -> list[MCPTool]:
        exposed = []
        for tool in await super().list_tools():
            spec = self.adapter.exposed_spec(tool.name)
            if spec is not None:
                exposed.append(tool.model_copy(update={"input_schema": spec.args_schema.model_json_schema()}))
        return exposed

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context | None = None,
    ) -> CallToolResult | InputRequiredResult:
        spec = self.adapter.exposed_spec(name)
        if spec is None:
            raise ToolError(MCP_SCOPE_ERROR)
        # Validate the wire values before the SDK normalizes types or drops unknown keys.
        try:
            spec.args_schema.model_validate(arguments)
        except ValidationError:
            raise ToolError("tool rejected: invalid_arguments") from None
        return await super().call_tool(name, arguments, context)


def _wrap_tool(adapter: McpTradeAdapter, spec: ToolSpec) -> Callable[..., Awaitable[dict[str, Any]]]:
    async def invoke(*, ctx: Context, **arguments: Any) -> dict[str, Any]:
        return await adapter.aexecute(spec.name, arguments, ctx.headers)

    # add_tool derives its wrapper metadata from the same typed fields and defaults.
    parameters = [Parameter("ctx", Parameter.KEYWORD_ONLY, annotation=Context)]
    for name, field in spec.args_schema.model_fields.items():
        parameters.append(Parameter(
            name, Parameter.KEYWORD_ONLY, annotation=field.rebuild_annotation(),
            default=Parameter.empty if field.is_required() else field.default,
        ))
    invoke.__name__ = spec.name
    invoke.__doc__ = spec.description
    setattr(invoke, "__signature__", Signature(parameters, return_annotation=dict[str, Any]))
    return invoke


def create_mcp_server(
    settings: Settings,
    gateway_client: TradeGatewayClient | None = None,
) -> MCPServer:
    adapter = McpTradeAdapter(settings, gateway_client)
    server = McpTradeServer(adapter)
    for name in sorted(MCP_EXPOSED_TOOL_NAMES):
        spec = adapter.exposed_spec(name)
        if spec is None:
            raise ValueError(f"MCP exposure requires a registered read tool: {name}")
        server.add_tool(
            _wrap_tool(adapter, spec),
            name=name,
            annotations=READ_ONLY_ANNOTATIONS,
            structured_output=True,
        )
    return server


class McpInternalTokenMiddleware:
    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not _has_internal_token(Headers(scope=scope), self.token):
            response = JSONResponse({"detail": "invalid MCP internal token"}, status_code=401)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_mcp_asgi_app(server: MCPServer, settings: Settings) -> ASGIApp:
    security = None
    if settings.mcp_allowed_hosts or settings.mcp_allowed_origins:
        security = TransportSecuritySettings(
            allowed_hosts=settings.mcp_allowed_hosts,
            allowed_origins=settings.mcp_allowed_origins,
        )
    app = server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        transport_security=security,
    )
    sdk_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with gateway_http_client(settings), sdk_lifespan(application) as state:
            yield state

    app.router.lifespan_context = lifespan
    app.add_middleware(McpInternalTokenMiddleware, token=settings.mcp_internal_token)
    return app
