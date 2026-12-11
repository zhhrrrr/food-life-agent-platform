import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.api.chat import router as chat_router
from app.api.chat import session_memory
from app.api.indexing import router as indexing_router
from app.api.runs import router as runs_router
from app.api.trade import router as trade_router
from app.core.async_runtime import run_blocking
from app.core.config import get_settings
from app.core.errors import (
    FoodAgentError,
    food_agent_error_handler,
    unhandled_error_handler,
)
from app.core.logging import configure_logging
from app.core.metrics import HTTP_DURATION, HTTP_REQUESTS, metrics_response
from app.core.readiness import readiness_checks
from app.mcp.server import build_mcp_asgi_app, create_mcp_server
from app.llm.transport import close_provider_clients
from app.memory.delivery import get_memory_delivery
from app.memory.session_memory import close_memory_client, session_memory_cache
from app.orchestration.service import OrchestrationService, close_orchestration_service
from app.sync.es_reconciliation import start_es_reconciliation, stop_es_reconciliation
from app.sync.es_sync_consumer import start_es_sync_consumer, stop_es_sync_consumer
from app.sync.memory_sync_consumer import (
    start_memory_sync_consumer,
    stop_memory_sync_consumer,
)
from app.tools.runtime import close_tool_pools
from app.trade.gateway_client import gateway_http_client
from app.trade.service import TradeWorkflowService, close_trade_service

settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger("food_agent.api")
mcp_server = create_mcp_server(settings) if settings.mcp_enabled else None
mcp_asgi_app = (
    build_mcp_asgi_app(mcp_server, settings) if mcp_server is not None else None
)


@asynccontextmanager
async def lifespan(application: FastAPI):
    try:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(gateway_http_client(settings))
            await stack.enter_async_context(session_memory_cache(settings))
            stack.push_async_callback(close_provider_clients)
            stack.push_async_callback(session_memory.aclose)
            if mcp_server is not None:
                await stack.enter_async_context(mcp_server.session_manager.run())
            trade = TradeWorkflowService(settings, initialize=False)
            stack.push_async_callback(trade.aclose)
            await trade.astart()
            orchestration = OrchestrationService(settings, trade_service=trade, initialize=False)
            stack.push_async_callback(orchestration.aclose)
            await orchestration.astart()
            application.state.trade_workflow = trade
            application.state.orchestration = orchestration
            if settings.session_memory_enabled:
                orchestration.memory_delivery.astart()
            start_es_sync_consumer(settings)
            start_es_reconciliation(settings)
            start_memory_sync_consumer(settings)
            yield
    finally:
        application.state.trade_workflow = None
        application.state.orchestration = None
        try:
            await run_blocking(_close_legacy_resources, namespace="runtime-shutdown", workers=1)
        finally:
            close_tool_pools()


def _close_legacy_resources():
    close_orchestration_service()
    if get_memory_delivery.cache_info().currsize:
        get_memory_delivery().close()
        get_memory_delivery.cache_clear()
    close_trade_service()
    stop_memory_sync_consumer()
    session_memory.close()
    close_memory_client()
    stop_es_reconciliation()
    stop_es_sync_consumer()
    from app.core.langsmith import close_langsmith
    close_langsmith()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)
app.include_router(trade_router)
app.include_router(runs_router)
app.add_exception_handler(FoodAgentError, food_agent_error_handler)
app.add_exception_handler(Exception, unhandled_error_handler)


@app.middleware("http")
async def request_context_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    request_id = request.headers.get("X-Request-Id", str(uuid4()))
    request.state.request_id = request_id
    start_time = time.perf_counter()

    response = await call_next(request)

    latency_ms = (time.perf_counter() - start_time) * 1000
    response.headers["X-Request-Id"] = request_id

    route = getattr(request.scope.get("route"), "path", "unmatched")
    method = request.method if request.method in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"} else "OTHER"
    HTTP_REQUESTS.labels(
        method=method,
        route=route,
        status=str(response.status_code),
    ).inc()
    HTTP_DURATION.labels(method=method, route=route).observe(
        latency_ms / 1000
    )

    logger.info(
        "http_request request_id=%s method=%s path=%s status_code=%s latency_ms=%.2f",
        request_id,
        request.method,
        request.url.path,
        response.status_code,
        latency_ms,
    )
    return response


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/live")
def liveness() -> dict[str, str]:
    return {"status": "ok", "version": settings.app_version}


@app.get("/health/ready")
def readiness() -> JSONResponse:
    checks = readiness_checks(settings)
    ready = all(checks.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "version": settings.app_version,
            "checks": checks,
        },
    )


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return metrics_response()


app.include_router(chat_router)
app.include_router(indexing_router)
if mcp_asgi_app is not None:
    app.mount(settings.mcp_mount_path, mcp_asgi_app)
