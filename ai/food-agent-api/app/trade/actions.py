"""Fixed Java write endpoints, isolated from the read-only MCP registry."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.tools.models import ToolCall, ToolContext, ToolSpec
from app.tools.registry import ToolRegistry
from app.tools.budget import bounded_http_timeout
from app.trade.gateway_client import gateway_request_client, gateway_timeout

REFUND_RECOVERABLE_REJECTIONS = frozenset({
    "refund order processing; retry later",
    "refund request created concurrently; retry",
})
REFUND_IN_PROGRESS_MESSAGE = "退款仍在处理中，请恢复原工作流核对退款结果。"


def is_legacy_refund_rejection(status: str | None, message: str | None) -> bool:
    return status == "failed" and message in REFUND_RECOVERABLE_REJECTIONS


class ActionResult(BaseModel):
    status: str
    data: dict = Field(default_factory=dict)
    message: str = ""


class OrderArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    order_id: int = Field(gt=0)


class CreateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    package_id: int = Field(gt=0)
    quantity: int = Field(ge=1, le=99)
    user_coupon_id: int | None = Field(default=None, gt=0)
    expected_unit_price: int | None = Field(default=None, ge=0)
    expected_pay_amount: int | None = Field(default=None, ge=0)


class RefundArgs(OrderArgs):
    refund_reason: str = Field(min_length=1, max_length=255)


class FavoriteShopArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    shop_id: int = Field(gt=0)


class ReviewOrderArgs(OrderArgs):
    review_score: int = Field(ge=1, le=5)
    review_content: str = Field(min_length=1, max_length=500)


class GroupBuyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    package_id: int = Field(gt=0)
    quantity: int = Field(ge=1, le=1)
    team_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    expected_unit_price: int = Field(ge=0)
    expected_activity_id: int = Field(gt=0)


class SeckillArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    activity_id: int = Field(gt=0)
    quantity: int = Field(ge=1, le=1)
    expected_unit_price: int = Field(ge=0)


class PaymentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pay_order_no: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class _ActionRequest:
    path: str
    body: dict | None
    recoverable_rejections: frozenset[str] = frozenset()
    identity_field: str = ""


class _TradeActionRequests:
    """Build the same fixed writes for both transports."""

    @staticmethod
    def create(args: CreateArgs, operation_id: str) -> _ActionRequest:
        return _ActionRequest("/api/trade/orders/normal", {
            "packageId": args.package_id, "quantity": args.quantity,
            "userCouponId": args.user_coupon_id, "requestId": operation_id,
            "expectedUnitPrice": args.expected_unit_price,
            "expectedPayAmount": args.expected_pay_amount,
            "requirePositivePayAmount": True,
        }, identity_field="orderId")

    @staticmethod
    def pay(args: OrderArgs) -> _ActionRequest:
        return _ActionRequest(f"/api/trade/pay/orders/{args.order_id}/prepare", {
            "source": "FOOD_LIFE_AGENT", "channel": "ALIPAY_SANDBOX",
        })

    @staticmethod
    def group_buy(args: GroupBuyArgs, operation_id: str) -> _ActionRequest:
        return _ActionRequest("/api/trade/orders/group-buy", {"packageId": args.package_id, "quantity": args.quantity,
            "teamId": args.team_id, "requestId": operation_id, "expectedUnitPrice": args.expected_unit_price,
            "expectedActivityId": args.expected_activity_id, "requirePositivePayAmount": True}, identity_field="orderId")

    @staticmethod
    def seckill(args: SeckillArgs, operation_id: str) -> _ActionRequest:
        return _ActionRequest("/api/trade/orders/seckill/async", {"activityId": args.activity_id, "quantity": args.quantity,
            "requestId": operation_id, "expectedUnitPrice": args.expected_unit_price, "requirePositivePayAmount": True}, identity_field="requestNo")

    @staticmethod
    def sync_payment(args: PaymentArgs) -> _ActionRequest:
        return _ActionRequest(f"/api/trade/pay/orders/{args.pay_order_no}/sync", None)

    @staticmethod
    def cancel(args: OrderArgs) -> _ActionRequest:
        return _ActionRequest(f"/api/trade/orders/{args.order_id}/cancel", None)

    @staticmethod
    def refund(args: RefundArgs) -> _ActionRequest:
        return _ActionRequest(f"/api/trade/orders/{args.order_id}/refund/apply", {
            "source": "FOOD_LIFE_AGENT", "channel": "ALIPAY_SANDBOX",
            "refundReason": args.refund_reason,
        }, recoverable_rejections=REFUND_RECOVERABLE_REJECTIONS)

    @staticmethod
    def favorite_shop(args: FavoriteShopArgs) -> _ActionRequest:
        return _ActionRequest(f"/api/favorites/shops/{args.shop_id}", None)

    @staticmethod
    def review_order(args: ReviewOrderArgs) -> _ActionRequest:
        return _ActionRequest("/api/reviews", {"orderId": args.order_id, "score": args.review_score,
            "content": args.review_content})

    @staticmethod
    def redeem_order(args: OrderArgs) -> _ActionRequest:
        return _ActionRequest(f"/api/trade/orders/{args.order_id}/use/local", None)


class TradeActionClient:
    def __init__(self, settings: Settings, *, async_client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._async_client = async_client
        self._requests = _TradeActionRequests()

    def create(self, args: CreateArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.create(args, context.operation_id), context)

    async def acreate(self, args: CreateArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.create(args, context.operation_id), context)

    def pay(self, args: OrderArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.pay(args), context)

    async def apay(self, args: OrderArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.pay(args), context)

    def group_buy(self, args: GroupBuyArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.group_buy(args, context.operation_id), context)

    async def agroup_buy(self, args: GroupBuyArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.group_buy(args, context.operation_id), context)

    def seckill(self, args: SeckillArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.seckill(args, context.operation_id), context)

    async def aseckill(self, args: SeckillArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.seckill(args, context.operation_id), context)

    def sync_payment(self, args: PaymentArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.sync_payment(args), context)

    async def async_payment(self, args: PaymentArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.sync_payment(args), context)

    def cancel(self, args: OrderArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.cancel(args), context)

    async def acancel(self, args: OrderArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.cancel(args), context)

    def refund(self, args: RefundArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.refund(args), context)

    async def arefund(self, args: RefundArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.refund(args), context)

    def favorite_shop(self, args: FavoriteShopArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.favorite_shop(args), context)

    async def afavorite_shop(self, args: FavoriteShopArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.favorite_shop(args), context)

    def review_order(self, args: ReviewOrderArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.review_order(args), context)

    async def areview_order(self, args: ReviewOrderArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.review_order(args), context)

    def redeem_order(self, args: OrderArgs, context: ToolContext) -> ActionResult:
        return self._post(self._requests.redeem_order(args), context)

    async def aredeem_order(self, args: OrderArgs, context: ToolContext) -> ActionResult:
        return await self._apost(self._requests.redeem_order(args), context)

    @staticmethod
    def _headers(context: ToolContext) -> dict[str, str]:
        return {"Authorization": context.authorization, "Idempotency-Key": context.operation_id}

    def _post(self, write: _ActionRequest, context: ToolContext) -> ActionResult:
        if not context.authorization.strip():
            return ActionResult(status="unauthorized", message="请先登录。")
        url = self.settings.java_gateway_base_url.rstrip("/") + write.path
        try:
            response = httpx.post(
                url, json=write.body, headers=self._headers(context),
                timeout=bounded_http_timeout(self.settings.trade_gateway_timeout_seconds), trust_env=False,
            )
        except (httpx.HTTPError, ValueError):
            return self._uncertain()
        return self._decode(response, write)

    async def _apost(self, write: _ActionRequest, context: ToolContext) -> ActionResult:
        if not context.authorization.strip():
            return ActionResult(status="unauthorized", message="请先登录。")
        url = self.settings.java_gateway_base_url.rstrip("/") + write.path
        timeout = bounded_http_timeout(self.settings.trade_gateway_timeout_seconds)
        try:
            async with asyncio.timeout(timeout), gateway_request_client(self.settings, self._async_client) as client:
                response = await client.post(url, json=write.body, headers=self._headers(context),
                                             timeout=gateway_timeout(timeout), follow_redirects=False)
        except (httpx.HTTPError, TimeoutError, ValueError):
            return self._uncertain()
        return self._decode(response, write)

    @staticmethod
    def _uncertain() -> ActionResult:
        # A lost response cannot confirm whether Java committed the write.
        return ActionResult(status="uncertain", message="交易结果暂未确认，请使用同一工作流恢复。")

    @classmethod
    def _decode(cls, response: httpx.Response, write: _ActionRequest) -> ActionResult:
        try:
            if response.status_code in (401, 403):
                return ActionResult(status="unauthorized", message="登录已失效或无权操作该订单。")
            if response.status_code == 408 or response.status_code >= 500:
                return ActionResult(status="uncertain", message="交易服务未能确认结果，请查询订单后恢复。")
            if response.status_code != 200:
                return ActionResult(status="failed", message="交易请求被拒绝。")
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid envelope")
            code = str(payload.get("code"))
            if code != "0000":
                message = str(payload.get("message") or "业务操作失败。")
                if code == "400" and message in write.recoverable_rejections:
                    # Java's refund controller uses code 400 for these journal contention responses.
                    return ActionResult(status="uncertain", message=REFUND_IN_PROGRESS_MESSAGE)
                return ActionResult(status="uncertain" if code in {"408", "500", "503", "504"} else "failed",
                                    message=message[:500])
            data = payload.get("data")
            if not isinstance(data, dict):
                raise ValueError("invalid trade result")
            result = ActionResult(status="success", data=data)
            return cls._creation_result(result, write.identity_field) if write.identity_field else result
        except ValueError:
            return cls._uncertain()

    @staticmethod
    def _creation_result(result: ActionResult, key: str) -> ActionResult:
        import re
        value = result.data.get(key)
        valid = (type(value) is int and value > 0) if key == "orderId" else isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value)
        if result.status == "success" and not valid:
            return ActionResult(status="uncertain", message="交易服务返回缺少有效结果标识，请恢复同一工作流核对。")
        if result.status == "success" and result.data.get("payAmount") == 0:
            return result.model_copy(update={"message": "已核对历史订单。应付金额为零，当前支付流程暂不支持零元结算。"})
        return result


ACTION_TOOLS = {"create": "trade_create_order", "group_buy": "trade_create_group_buy", "seckill": "trade_submit_seckill",
                "pay": "trade_prepare_alipay", "cancel": "trade_cancel_order", "refund": "trade_apply_refund", "sync_payment": "trade_sync_payment",
                "favorite_shop": "trade_favorite_shop", "review_order": "trade_review_order", "redeem_order": "trade_redeem_order_local"}


def _run_action(client, action, args, context):
    return getattr(client, action)(args, context)


def build_action_registry(client: TradeActionClient) -> ToolRegistry:
    return ToolRegistry([
        ToolSpec(
            name=ACTION_TOOLS[action], description=description, args_schema=schema,
            handler=partial(_run_action, client, action), capabilities=frozenset({action}),
            requires_authorization=True, risk="write", async_handler=getattr(client, "a" + action, None),
        )
        for action, description, schema in [
            ("create", "Create a normal package order with confirmed quantity and optional coupon.", CreateArgs),
            ("group_buy", "Open a group-buy team (team_id null) or join the exact confirmed team; quantity must be 1.", GroupBuyArgs),
            ("seckill", "Submit an async seckill request, quantity 1. A requestNo is not a completed order.", SeckillArgs),
            ("sync_payment", "Reconcile a confirmed payment with Alipay; never fabricate payment success.", PaymentArgs),
            ("pay", "Prepare an Alipay SANDBOX checkout, without asserting payment success.", OrderArgs),
            ("cancel", "Cancel the confirmed unpaid order.", OrderArgs),
            ("refund", "Apply for refund for the confirmed order and reason; does not approve a refund.", RefundArgs),
            ("favorite_shop", "Favorite the confirmed shop for the signed-in user.", FavoriteShopArgs),
            ("review_order", "Publish the confirmed rating and text for the signed-in user's used order.", ReviewOrderArgs),
            ("redeem_order", "Redeem the confirmed paid order using the local checkout flow.", OrderArgs),
        ]
    ])


def build_action_call(action: str, params: dict, registry: ToolRegistry) -> ToolCall:
    """Build the deterministic write proposal; HITL decides whether it can run."""
    if action == "create":
        action = {"NORMAL": "create", "GROUP_BUY": "group_buy", "SECKILL": "seckill"}[params.get("trade_type") or "NORMAL"]
    name = ACTION_TOOLS[action]
    spec = registry.get(name)
    args = spec.args_schema.model_validate({key: params[key] for key in spec.args_schema.model_fields if key in params})
    return ToolCall(name=name, arguments=args.model_dump())
