import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from app.core.config import Settings, get_settings
from app.tools.budget import bounded_http_timeout

logger = logging.getLogger("food_agent.trade.gateway")
TRANSIENT_UPSTREAM_CODES = {"408", "429", "500", "502", "503", "504"}

GatewayQueryStatus = Literal[
    "success",
    "missing_parameter",
    "missing_authorization",
    "not_found",
    "unavailable",
]


class GatewayQueryResult(BaseModel):
    capability: str
    status: GatewayQueryStatus
    endpoint: str = ""
    data: Any = None
    message: str = ""
    reference_id: str = ""
    reference_title: str = ""
    retryable: bool = False
    error_code: str = ""

    @property
    def has_data(self) -> bool:
        return self.status == "success" and self.data is not None


_GATEWAY_CLIENTS: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}


def _new_gateway_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        trust_env=False,
        # The gateway uses per-request Authorization across different users.
        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        limits=httpx.Limits(max_connections=settings.tool_max_concurrent_calls,
                            max_keepalive_connections=settings.tool_max_concurrent_calls,
                            keepalive_expiry=30.0),
        timeout=gateway_timeout(settings.trade_gateway_timeout_seconds),
    )


def gateway_timeout(seconds: float) -> httpx.Timeout:
    return httpx.Timeout(seconds, connect=min(3.0, seconds))


@asynccontextmanager
async def gateway_http_client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """Own the Java gateway connection pool for this ASGI event loop."""
    loop = asyncio.get_running_loop()
    if loop in _GATEWAY_CLIENTS:
        yield _GATEWAY_CLIENTS[loop]
        return
    async with _new_gateway_client(settings) as client:
        _GATEWAY_CLIENTS[loop] = client
        try:
            yield client
        finally:
            del _GATEWAY_CLIENTS[loop]


@asynccontextmanager
async def gateway_request_client(
    settings: Settings, client: httpx.AsyncClient | None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Borrow the lifespan pool or scope a client to a standalone call."""
    client = client or _GATEWAY_CLIENTS.get(asyncio.get_running_loop())
    if client is not None:
        yield client
    else:
        async with _new_gateway_client(settings) as temporary:
            yield temporary


@dataclass(frozen=True)
class _GatewayRead:
    capability: str
    path: str
    reference_id: str
    reference_title: str
    authorization: str = ""
    params: dict[str, object] | None = None
    require_authorization: bool = False

    @property
    def headers(self) -> dict[str, str]:
        return {"authorization": self.authorization} if self.authorization.strip() else {}

    def authorization_error(self) -> GatewayQueryResult | None:
        if self.require_authorization and not self.authorization.strip():
            return GatewayQueryResult(
                capability=self.capability, status="missing_authorization", endpoint=self.path,
                message="该查询需要登录用户的 Authorization。",
            )
        return None


class _TradeReadRequests:
    """Build request data shared by both transports."""

    _get = staticmethod(_GatewayRead)

    @staticmethod
    def _authorized_get(**params) -> _GatewayRead:
        return _GatewayRead(**params, require_authorization=True)

    def list_favorite_shops(self, authorization: str) -> _GatewayRead:
        return self._get(capability="favorite_shops", path="/api/favorites/shops", authorization=authorization,
                         params={"pageSize": 20}, reference_id="my-favorite-shops", reference_title="我的收藏店铺")

    def get_shop_homepage(self, shop_id: int, authorization: str) -> _GatewayRead:
        return self._get(capability="shop_homepage", path=f"/api/shop-homepage/{shop_id}", authorization=authorization,
                         reference_id=f"shop-{shop_id}", reference_title="门店主页")

    def get_my_order_review(self, order_id: int, authorization: str) -> _GatewayRead:
        return self._get(capability="order_review", path=f"/api/reviews/my/order/{order_id}", authorization=authorization,
                         reference_id=f"order-review-{order_id}", reference_title="我的订单评价")

    def get_package_snapshot(self, package_id: int) -> _GatewayRead:
        return self._get(
            capability="package_snapshot",
            path=f"/api/package/trade-snapshot/{package_id}",
            reference_id=f"package:{package_id}:trade-snapshot",
            reference_title=f"套餐 {package_id} 实时交易快照",
        )

    def get_discovery(self, params: dict[str, object]) -> _GatewayRead:
        return self._get(capability="structured_discovery", path="/api/shop/discovery", params=params,
                         reference_id="business-discovery", reference_title="有效商家与套餐数据库查询")

    def get_shop_snapshots(self, shop_ids: list[int]) -> _GatewayRead:
        return self._get(capability="shop_snapshots", path="/api/shop/discovery/snapshots",
                         params={"shopIds": shop_ids},
                         reference_id="shop-snapshots", reference_title="在营商家实时快照")

    def preview_normal_order(self, package_id: int, quantity: int, authorization: str,
                             user_coupon_id: int | None = None, auto_coupon: bool = False) -> _GatewayRead:
        params = {"packageId": package_id, "quantity": quantity, "autoCoupon": str(auto_coupon).lower()}
        if user_coupon_id is not None:
            params["userCouponId"] = user_coupon_id
        return self._authorized_get(capability="normal_order_preview", path="/api/trade/orders/normal/preview",
            authorization=authorization, params=params, reference_id=f"normal-order-preview:package:{package_id}",
            reference_title="普通订单实时原价、优惠和应付金额")

    def list_coupon_templates(
        self,
        authorization: str,
        limit: int = 10,
    ) -> _GatewayRead:
        return self._authorized_get(
            capability="coupon_query",
            path="/api/trade/coupons/templates",
            authorization=authorization,
            params={"limit": limit},
            reference_id="coupon:available-templates",
            reference_title="当前可领取优惠券",
        )

    def get_package_snapshots(self, package_ids: list[int]) -> _GatewayRead:
        return self._get(
            capability="package_snapshots",
            path="/api/package/trade-snapshots",
            params={"packageIds": ",".join(str(item) for item in dict.fromkeys(package_ids))},
            reference_id="package:batch:trade-snapshots",
            reference_title="候选套餐当前交易信息",
        )

    def list_my_coupons(
        self,
        authorization: str,
        coupon_status: str = "UNUSED",
        limit: int = 10,
    ) -> _GatewayRead:
        return self._authorized_get(
            capability="coupon_query",
            path="/api/trade/coupons/mine",
            authorization=authorization,
            params={"couponStatus": coupon_status, "limit": limit},
            reference_id="coupon:mine",
            reference_title="当前用户优惠券",
        )

    def list_group_buy_teams(
        self,
        package_id: int,
        authorization: str,
        limit: int = 10,
    ) -> _GatewayRead:
        return self._authorized_get(
            capability="group_buy_query",
            path="/api/trade/group-buy/teams",
            authorization=authorization,
            params={"packageId": package_id, "limit": limit},
            reference_id=f"group-buy:package:{package_id}",
            reference_title=f"套餐 {package_id} 可参与拼团",
        )

    def get_group_buy_team(
        self,
        team_id: str,
        authorization: str,
    ) -> _GatewayRead:
        safe_team_id = quote(team_id, safe="")
        return self._authorized_get(
            capability="group_buy_query",
            path=f"/api/trade/group-buy/teams/{safe_team_id}",
            authorization=authorization,
            reference_id=f"group-buy:team:{team_id}",
            reference_title=f"拼团队伍 {team_id}",
        )

    def list_my_group_buy_orders(
        self,
        authorization: str,
        page_size: int = 10,
    ) -> _GatewayRead:
        return self._authorized_get(
            capability="group_buy_query",
            path="/api/trade/group-buy/orders",
            authorization=authorization,
            params={"pageSize": page_size},
            reference_id="group-buy:my-orders",
            reference_title="当前用户拼团订单",
        )

    def get_order(self, order_id: int, authorization: str) -> _GatewayRead:
        return self._authorized_get(
            capability="order_query",
            path=f"/api/trade/orders/{order_id}",
            authorization=authorization,
            reference_id=f"order:{order_id}",
            reference_title=f"订单 {order_id} 实时详情",
        )

    def list_orders(
        self,
        authorization: str,
        page_size: int = 10,
    ) -> _GatewayRead:
        return self._authorized_get(
            capability="order_query",
            path="/api/trade/orders",
            authorization=authorization,
            params={"pageSize": page_size},
            reference_id="order:mine",
            reference_title="当前用户订单列表",
        )

    def get_group_buy_activity(self, package_id: int, authorization: str) -> _GatewayRead:
        return self._authorized_get(capability="group_buy_query", path=f"/api/trade/group-buy/activities/package/{package_id}",
            authorization=authorization, reference_id=f"group-buy:activity:package:{package_id}", reference_title="拼团活动价格与购买条件")

    def list_seckill_activities(self, authorization: str, package_id: int | None = None, limit: int = 20) -> _GatewayRead:
        return self._authorized_get(capability="seckill_query", path="/api/trade/seckill/activities", authorization=authorization,
            params={**({"packageId": package_id} if package_id is not None else {}), "limit": limit},
            reference_id=f"seckill:activities:{package_id or 'all'}", reference_title="秒杀活动价格、时间和库存")

    def get_seckill_activity(self, activity_id: int, authorization: str) -> _GatewayRead:
        return self._authorized_get(capability="seckill_query", path=f"/api/trade/seckill/activities/{activity_id}",
            authorization=authorization, reference_id=f"seckill:activity:{activity_id}", reference_title="指定秒杀活动实时信息")

    def get_seckill_request(self, request_no: str, authorization: str) -> _GatewayRead:
        return self._authorized_get(capability="seckill_request", path=f"/api/trade/seckill/order-requests/{quote(request_no, safe='')}",
            authorization=authorization, reference_id=f"seckill:request:{request_no}", reference_title="秒杀请求处理结果")

    def get_payment(self, pay_order_no: str, authorization: str) -> _GatewayRead:
        return self._authorized_get(capability="payment_query", path=f"/api/trade/pay/orders/{quote(pay_order_no, safe='')}",
            authorization=authorization, reference_id=f"payment:{pay_order_no}", reference_title="支付单当前状态")


class TradeGatewayClient:
    """Allow-listed Java Gateway reads for TradeAgent."""

    def __init__(
        self,
        settings: Settings | None = None,
        timeout_seconds: float = 5.0,
        *,
        async_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.timeout_seconds = timeout_seconds
        self._async_client = async_client
        self._reads = _TradeReadRequests()

    def list_favorite_shops(self, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.list_favorite_shops(authorization))

    async def alist_favorite_shops(self, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.list_favorite_shops(authorization))

    def get_shop_homepage(self, shop_id: int, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.get_shop_homepage(shop_id, authorization))

    async def aget_shop_homepage(self, shop_id: int, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.get_shop_homepage(shop_id, authorization))

    def get_my_order_review(self, order_id: int, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.get_my_order_review(order_id, authorization))

    async def aget_my_order_review(self, order_id: int, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.get_my_order_review(order_id, authorization))

    def get_package_snapshot(self, package_id: int) -> GatewayQueryResult:
        return self._get(self._reads.get_package_snapshot(package_id))

    async def aget_package_snapshot(self, package_id: int) -> GatewayQueryResult:
        return await self._aget(self._reads.get_package_snapshot(package_id))

    def get_discovery(self, params: dict[str, object]) -> GatewayQueryResult:
        return self._get(self._reads.get_discovery(params))

    async def aget_discovery(self, params: dict[str, object]) -> GatewayQueryResult:
        return await self._aget(self._reads.get_discovery(params))

    def get_shop_snapshots(self, shop_ids: list[int]) -> GatewayQueryResult:
        return self._get(self._reads.get_shop_snapshots(shop_ids))

    async def aget_shop_snapshots(self, shop_ids: list[int]) -> GatewayQueryResult:
        return await self._aget(self._reads.get_shop_snapshots(shop_ids))

    def preview_normal_order(self, package_id: int, quantity: int, authorization: str,
                             user_coupon_id: int | None = None, auto_coupon: bool = False) -> GatewayQueryResult:
        return self._get(self._reads.preview_normal_order(package_id, quantity, authorization, user_coupon_id, auto_coupon))

    async def apreview_normal_order(self, package_id: int, quantity: int, authorization: str,
                             user_coupon_id: int | None = None, auto_coupon: bool = False) -> GatewayQueryResult:
        return await self._aget(self._reads.preview_normal_order(package_id, quantity, authorization, user_coupon_id, auto_coupon))

    def list_coupon_templates(
        self,
        authorization: str,
        limit: int = 10,
    ) -> GatewayQueryResult:
        return self._get(self._reads.list_coupon_templates(authorization, limit))

    async def alist_coupon_templates(
        self,
        authorization: str,
        limit: int = 10,
    ) -> GatewayQueryResult:
        return await self._aget(self._reads.list_coupon_templates(authorization, limit))

    def get_package_snapshots(self, package_ids: list[int]) -> GatewayQueryResult:
        return self._get(self._reads.get_package_snapshots(package_ids))

    async def aget_package_snapshots(self, package_ids: list[int]) -> GatewayQueryResult:
        return await self._aget(self._reads.get_package_snapshots(package_ids))

    def list_my_coupons(
        self,
        authorization: str,
        coupon_status: str = "UNUSED",
        limit: int = 10,
    ) -> GatewayQueryResult:
        return self._get(self._reads.list_my_coupons(authorization, coupon_status, limit))

    async def alist_my_coupons(
        self,
        authorization: str,
        coupon_status: str = "UNUSED",
        limit: int = 10,
    ) -> GatewayQueryResult:
        return await self._aget(self._reads.list_my_coupons(authorization, coupon_status, limit))

    def list_group_buy_teams(
        self,
        package_id: int,
        authorization: str,
        limit: int = 10,
    ) -> GatewayQueryResult:
        return self._get(self._reads.list_group_buy_teams(package_id, authorization, limit))

    async def alist_group_buy_teams(
        self,
        package_id: int,
        authorization: str,
        limit: int = 10,
    ) -> GatewayQueryResult:
        return await self._aget(self._reads.list_group_buy_teams(package_id, authorization, limit))

    def get_group_buy_team(
        self,
        team_id: str,
        authorization: str,
    ) -> GatewayQueryResult:
        return self._get(self._reads.get_group_buy_team(team_id, authorization))

    async def aget_group_buy_team(
        self,
        team_id: str,
        authorization: str,
    ) -> GatewayQueryResult:
        return await self._aget(self._reads.get_group_buy_team(team_id, authorization))

    def list_my_group_buy_orders(
        self,
        authorization: str,
        page_size: int = 10,
    ) -> GatewayQueryResult:
        return self._get(self._reads.list_my_group_buy_orders(authorization, page_size))

    async def alist_my_group_buy_orders(
        self,
        authorization: str,
        page_size: int = 10,
    ) -> GatewayQueryResult:
        return await self._aget(self._reads.list_my_group_buy_orders(authorization, page_size))

    def get_order(self, order_id: int, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.get_order(order_id, authorization))

    async def aget_order(self, order_id: int, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.get_order(order_id, authorization))

    def list_orders(
        self,
        authorization: str,
        page_size: int = 10,
    ) -> GatewayQueryResult:
        return self._get(self._reads.list_orders(authorization, page_size))

    async def alist_orders(
        self,
        authorization: str,
        page_size: int = 10,
    ) -> GatewayQueryResult:
        return await self._aget(self._reads.list_orders(authorization, page_size))

    def get_group_buy_activity(self, package_id: int, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.get_group_buy_activity(package_id, authorization))

    async def aget_group_buy_activity(self, package_id: int, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.get_group_buy_activity(package_id, authorization))

    def list_seckill_activities(self, authorization: str, package_id: int | None = None, limit: int = 20) -> GatewayQueryResult:
        return self._get(self._reads.list_seckill_activities(authorization, package_id, limit))

    async def alist_seckill_activities(self, authorization: str, package_id: int | None = None, limit: int = 20) -> GatewayQueryResult:
        return await self._aget(self._reads.list_seckill_activities(authorization, package_id, limit))

    def get_seckill_activity(self, activity_id: int, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.get_seckill_activity(activity_id, authorization))

    async def aget_seckill_activity(self, activity_id: int, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.get_seckill_activity(activity_id, authorization))

    def get_seckill_request(self, request_no: str, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.get_seckill_request(request_no, authorization))

    async def aget_seckill_request(self, request_no: str, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.get_seckill_request(request_no, authorization))

    def get_payment(self, pay_order_no: str, authorization: str) -> GatewayQueryResult:
        return self._get(self._reads.get_payment(pay_order_no, authorization))

    async def aget_payment(self, pay_order_no: str, authorization: str) -> GatewayQueryResult:
        return await self._aget(self._reads.get_payment(pay_order_no, authorization))

    def _get(self, lookup: _GatewayRead) -> GatewayQueryResult:
        if error := lookup.authorization_error():
            return error
        url = f"{self.settings.java_gateway_base_url.rstrip('/')}{lookup.path}"
        try:
            response = httpx.get(url, headers=lookup.headers, params=lookup.params,
                                 timeout=bounded_http_timeout(self.timeout_seconds), trust_env=False)
        except httpx.TransportError:
            return self._network_error(lookup)
        except httpx.HTTPError:
            return self._invalid_response(lookup)
        return self._decode(response, lookup)

    async def _aget(self, lookup: _GatewayRead) -> GatewayQueryResult:
        if error := lookup.authorization_error():
            return error
        url = f"{self.settings.java_gateway_base_url.rstrip('/')}{lookup.path}"
        timeout = bounded_http_timeout(self.timeout_seconds)
        try:
            async with asyncio.timeout(timeout), gateway_request_client(self.settings, self._async_client) as client:
                response = await client.get(url, headers=lookup.headers, params=lookup.params,
                                            timeout=gateway_timeout(timeout), follow_redirects=False)
        except (httpx.TransportError, TimeoutError):
            return self._network_error(lookup)
        except httpx.HTTPError:
            return self._invalid_response(lookup)
        return self._decode(response, lookup)

    @staticmethod
    def _network_error(lookup: _GatewayRead) -> GatewayQueryResult:
        logger.warning("trade_gateway_request_failed capability=%s path=%s", lookup.capability, lookup.path)
        return GatewayQueryResult(
            capability=lookup.capability, status="unavailable", endpoint=lookup.path,
            message="Java Gateway 查询暂不可用。", retryable=True, error_code="TOOL_NETWORK_ERROR",
        )

    @staticmethod
    def _invalid_response(lookup: _GatewayRead) -> GatewayQueryResult:
        return GatewayQueryResult(capability=lookup.capability, status="unavailable", endpoint=lookup.path,
                                  message="Java Gateway 响应无效。", error_code="TOOL_RESPONSE_INVALID")

    @staticmethod
    def _decode(response: httpx.Response, lookup: _GatewayRead) -> GatewayQueryResult:
        capability, path = lookup.capability, lookup.path
        if response.status_code in (401, 403):
            return GatewayQueryResult(capability=capability, status="missing_authorization",
                endpoint=path, message="登录失效或没有查询权限。", error_code="TOOL_AUTH_DENIED")

        if response.status_code == 404:
            return GatewayQueryResult(
                capability=capability,
                status="not_found",
                endpoint=path,
                message="未查询到对应业务数据。",
            )
        if response.status_code != 200:
            retryable = str(response.status_code) in TRANSIENT_UPSTREAM_CODES
            logger.warning(
                "trade_gateway_unavailable capability=%s path=%s status_code=%s",
                capability,
                path,
                response.status_code,
            )
            return GatewayQueryResult(
                capability=capability,
                status="unavailable",
                endpoint=path,
                message="Java Gateway 查询暂不可用。",
                retryable=retryable,
                error_code="TOOL_UPSTREAM_TRANSIENT" if retryable else "TOOL_UPSTREAM_REJECTED",
            )

        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError("response payload must be an object")
            code = str(payload.get("code", ""))
            if code != "0000":
                status: GatewayQueryStatus = "not_found" if code == "404" else "unavailable"
                retryable = code in TRANSIENT_UPSTREAM_CODES
                return GatewayQueryResult(
                    capability=capability,
                    status=status,
                    endpoint=path,
                    message=str(payload.get("message") or "Java 业务查询失败。"),
                    retryable=retryable,
                    error_code="TOOL_UPSTREAM_TRANSIENT" if retryable else "TOOL_BUSINESS_REJECTED",
                )
            data = payload.get("data")
        except (TypeError, ValueError):
            logger.exception("trade_gateway_invalid_payload capability=%s path=%s", capability, path)
            return GatewayQueryResult(
                capability=capability,
                status="unavailable",
                endpoint=path,
                message="Java Gateway 返回了无效数据。",
                error_code="TOOL_RESPONSE_INVALID",
            )

        return GatewayQueryResult(
            capability=capability,
            status="success",
            endpoint=path,
            data=data,
            reference_id=lookup.reference_id,
            reference_title=lookup.reference_title,
        )
