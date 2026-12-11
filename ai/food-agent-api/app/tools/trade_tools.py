from __future__ import annotations

from functools import partial
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from app.tools.models import ToolSpec
from app.tools.registry import ToolRegistry
from app.trade.gateway_client import TradeGatewayClient


class TradeToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ShopIdArgs(TradeToolArgs):
    shop_id: int = Field(gt=0)


class PackageIdArgs(TradeToolArgs):
    package_id: int = Field(gt=0)


class PackageIdsArgs(TradeToolArgs):
    package_ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=50)


class NormalOrderPreviewArgs(PackageIdArgs):
    quantity: int = Field(ge=1, le=99)
    user_coupon_id: int | None = Field(default=None, gt=0)
    auto_coupon: bool = False


class CouponTemplatesArgs(TradeToolArgs):
    limit: int = Field(default=10, ge=1, le=50)


class MyCouponsArgs(TradeToolArgs):
    coupon_status: Literal["UNUSED", "USED", "EXPIRED"] = "UNUSED"
    limit: int = Field(default=10, ge=1, le=50)


class GroupBuyTeamsArgs(TradeToolArgs):
    package_id: int = Field(gt=0)
    limit: int = Field(default=10, ge=1, le=50)


class GroupBuyTeamArgs(TradeToolArgs):
    team_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class PageSizeArgs(TradeToolArgs):
    page_size: int = Field(default=10, ge=1, le=50)


class OrderIdArgs(TradeToolArgs):
    order_id: int = Field(gt=0)


class ActivityIdArgs(TradeToolArgs):
    activity_id: int = Field(gt=0)


class SeckillActivitiesArgs(TradeToolArgs):
    package_id: int | None = Field(default=None, gt=0)
    limit: int = Field(default=20, ge=1, le=50)


class RequestNoArgs(TradeToolArgs):
    request_no: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


class PaymentNoArgs(TradeToolArgs):
    pay_order_no: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


def build_trade_tool_registry(client: TradeGatewayClient) -> ToolRegistry:
    def handlers(name, bind):
        def sync(*args, **kwargs):
            return getattr(client, name)(*args, **kwargs)

        native = getattr(client, "a" + name, None)
        return {"handler": partial(bind, sync), "async_handler": partial(bind, native) if native else None}

    return ToolRegistry(
        [
            ToolSpec(name="trade_list_favorite_shops", description="List the signed-in user's favorite shops.",
                args_schema=TradeToolArgs, capabilities=frozenset({"favorite_shops"}), requires_authorization=True,
                **handlers("list_favorite_shops", lambda method, args, ctx: method(ctx.authorization))),
            ToolSpec(name="trade_get_shop_homepage", description="Verify the selected shop and obtain its name.",
                args_schema=ShopIdArgs, capabilities=frozenset({"shop_homepage"}), requires_authorization=True,
                **handlers("get_shop_homepage", lambda method, args, ctx: method(args.shop_id, ctx.authorization))),
            ToolSpec(name="trade_get_my_order_review", description="Look up the signed-in user's published review for an order.",
                args_schema=OrderIdArgs, capabilities=frozenset({"order_review"}), requires_authorization=True,
                **handlers("get_my_order_review", lambda method, args, ctx: method(args.order_id, ctx.authorization))),
            ToolSpec(name="trade_get_group_buy_activity", description="Read actual group price, activity stock, dates and target count for a package.",
                args_schema=PackageIdArgs, capabilities=frozenset({"group_buy_query", "purchase_options"}), requires_authorization=True,
                **handlers("get_group_buy_activity", lambda method, args, ctx: method(args.package_id, ctx.authorization))),
            ToolSpec(name="trade_list_seckill_activities", description="List actual seckill activities, optionally filtered by package. Availability is advisory, not a reservation.",
                args_schema=SeckillActivitiesArgs, capabilities=frozenset({"seckill_query", "purchase_options"}), requires_authorization=True,
                **handlers("list_seckill_activities", lambda method, args, ctx: method(ctx.authorization, args.package_id, args.limit))),
            ToolSpec(name="trade_get_seckill_activity", description="Read actual price, stock, dates and limits for a specific seckill activity ID.",
                args_schema=ActivityIdArgs, capabilities=frozenset({"seckill_query"}), requires_authorization=True,
                **handlers("get_seckill_activity", lambda method, args, ctx: method(args.activity_id, ctx.authorization))),
            ToolSpec(name="trade_get_seckill_request", description="Read signed-in user's async seckill request result. Only SUCCESS with orderId means an order exists.",
                args_schema=RequestNoArgs, capabilities=frozenset({"seckill_request"}), requires_authorization=True,
                **handlers("get_seckill_request", lambda method, args, ctx: method(args.request_no, ctx.authorization))),
            ToolSpec(name="trade_get_payment", description="Read signed-in user's payment status; PREPARED is not payment success.",
                args_schema=PaymentNoArgs, capabilities=frozenset({"payment_query"}), requires_authorization=True,
                **handlers("get_payment", lambda method, args, ctx: method(args.pay_order_no, ctx.authorization))),
            ToolSpec(
                name="trade_get_package_snapshot",
                description="Get current price, stock, status and package/shop sales for one package ID.",
                args_schema=PackageIdArgs,
                capabilities=frozenset({"price_query", "stock_query", "sales_query", "order_preview"}),
                **handlers("get_package_snapshot", lambda method, args, _ctx: method(
                    cast(PackageIdArgs, args).package_id
                )),
            ),
            ToolSpec(
                name="trade_get_package_snapshots",
                description="Batch-read current price, stock, status and package/shop sales for 1 to 50 candidate package IDs.",
                args_schema=PackageIdsArgs,
                capabilities=frozenset({"price_query", "stock_query", "sales_query", "package_recommendation"}),
                **handlers("get_package_snapshots", lambda method, args, _ctx: method(
                    cast(PackageIdsArgs, args).package_ids
                )),
            ),
            ToolSpec(name="trade_preview_normal_order", description="Read the signed-in user's ordinary order quote and applicable coupon, without using it.",
                args_schema=NormalOrderPreviewArgs, capabilities=frozenset({"normal_order_preview"}), requires_authorization=True,
                **handlers("preview_normal_order", lambda method, args, ctx: method(args.package_id, args.quantity, ctx.authorization,
                    user_coupon_id=args.user_coupon_id, auto_coupon=args.auto_coupon))),
            ToolSpec(
                name="trade_list_coupon_templates",
                description="List coupon templates currently available to the signed-in user.",
                args_schema=CouponTemplatesArgs,
                capabilities=frozenset({"coupon_query"}),
                requires_authorization=True,
                **handlers("list_coupon_templates", lambda method, args, ctx: method(
                    ctx.authorization,
                    cast(CouponTemplatesArgs, args).limit,
                )),
            ),
            ToolSpec(
                name="trade_list_my_coupons",
                description="List coupons owned by the signed-in user.",
                args_schema=MyCouponsArgs,
                capabilities=frozenset({"coupon_query", "order_preview"}),
                requires_authorization=True,
                **handlers("list_my_coupons", lambda method, args, ctx: method(
                    ctx.authorization,
                    cast(MyCouponsArgs, args).coupon_status,
                    cast(MyCouponsArgs, args).limit,
                )),
            ),
            ToolSpec(
                name="trade_list_group_buy_teams",
                description="List active group-buy teams for one package ID.",
                args_schema=GroupBuyTeamsArgs,
                capabilities=frozenset({"group_buy_query"}),
                requires_authorization=True,
                **handlers("list_group_buy_teams", lambda method, args, ctx: method(
                    cast(GroupBuyTeamsArgs, args).package_id,
                    ctx.authorization,
                    cast(GroupBuyTeamsArgs, args).limit,
                )),
            ),
            ToolSpec(
                name="trade_get_group_buy_team",
                description="Get one group-buy team by team ID.",
                args_schema=GroupBuyTeamArgs,
                capabilities=frozenset({"group_buy_query"}),
                requires_authorization=True,
                **handlers("get_group_buy_team", lambda method, args, ctx: method(
                    cast(GroupBuyTeamArgs, args).team_id,
                    ctx.authorization,
                )),
            ),
            ToolSpec(
                name="trade_list_my_group_buy_orders",
                description="List group-buy orders owned by the signed-in user.",
                args_schema=PageSizeArgs,
                capabilities=frozenset({"group_buy_query"}),
                requires_authorization=True,
                **handlers("list_my_group_buy_orders", lambda method, args, ctx: method(
                    ctx.authorization,
                    cast(PageSizeArgs, args).page_size,
                )),
            ),
            ToolSpec(
                name="trade_get_order",
                description="Get current details for one order ID owned by the signed-in user.",
                args_schema=OrderIdArgs,
                capabilities=frozenset({"order_query"}),
                requires_authorization=True,
                **handlers("get_order", lambda method, args, ctx: method(
                    cast(OrderIdArgs, args).order_id,
                    ctx.authorization,
                )),
            ),
            ToolSpec(
                name="trade_list_my_orders",
                description="List recent orders owned by the signed-in user.",
                args_schema=PageSizeArgs,
                capabilities=frozenset({"order_query"}),
                requires_authorization=True,
                **handlers("list_orders", lambda method, args, ctx: method(
                    ctx.authorization,
                    cast(PageSizeArgs, args).page_size,
                )),
            ),
        ]
    )
