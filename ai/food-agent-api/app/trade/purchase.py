"""Read-only purchase facts. Every business read goes through registered tools."""
from __future__ import annotations

from app.tools.budget import tool_budgeted
from app.tools.executor import ToolExecutor
from app.tools.models import ToolCall, ToolContext
from app.tools.trade_tools import build_trade_tool_registry
from app.trade.gateway_client import GatewayQueryResult


class PurchaseFactsError(ValueError):
    pass


def purchase_advice_summary(data: dict) -> str:
    recommendation = data["recommended"]
    if recommendation:
        label = {"NORMAL": "普通购买", "GROUP_BUY": "拼团购买", "SECKILL": "秒杀购买"}[recommendation["trade_type"]]
        response = (f"按当前偏好，建议{label}，参考金额{recommendation['price_cents'] / 100:.2f}元。"
                    + recommendation.get("conditions", ""))
    else:
        response = "当前没有能确认满足预算和等待偏好的购买方案。"
    return response + data["note"]


def _normal_quote(data: dict, quantity: int, user_coupon_id: int | None, *, auto_coupon: bool = False) -> dict:
    total = data.get("totalAmount")
    discount = data.get("discountAmount")
    payable = data.get("payAmount")
    coupon_id = data.get("userCouponId")
    if (any(type(amount) is not int or amount < 0 for amount in (total, discount, payable))
            or total % quantity != 0 or payable != max(0, total - discount)
            or (coupon_id is not None and (type(coupon_id) is not int or coupon_id <= 0))
            or (discount > 0 and coupon_id is None)
            or (not auto_coupon and coupon_id != user_coupon_id)):
        raise PurchaseFactsError("普通订单实时金额无效，请稍后重试。")
    return {"unit_price_cents": total // quantity, "estimated_total_cents": total,
            "discount_amount_cents": total - payable, "payable_amount_cents": payable,
            "user_coupon_id": coupon_id}


class PurchaseReader:
    def __init__(self, client, settings):
        self.settings = settings
        self.registry = build_trade_tool_registry(client)
        self.executor = ToolExecutor(self.registry, settings=settings)

    def read(self, name: str, authorization: str, **arguments) -> GatewayQueryResult:
        return self.read_many([(name, arguments)], authorization)[name]

    async def aread(self, name: str, authorization: str, **arguments) -> GatewayQueryResult:
        return (await self.aread_many([(name, arguments)], authorization))[name]

    def read_many(self, calls: list[tuple[str, dict]], authorization: str) -> dict[str, GatewayQueryResult]:
        required, context = self._read_scope(calls, authorization)
        return self._read_results(required, self.executor.execute(required, context))

    async def aread_many(self, calls: list[tuple[str, dict]], authorization: str) -> dict[str, GatewayQueryResult]:
        required, context = self._read_scope(calls, authorization)
        executions = await self.executor.aexecute(required, context, concurrent_reads=True)
        return self._read_results(required, executions)

    @staticmethod
    def _read_scope(calls, authorization):
        required = [ToolCall(name=name, arguments=args) for name, args in calls]
        # This is a fixed business read set, not an LLM planning decision.
        return required, ToolContext(
            authorization=authorization,
            allowed_tool_names=frozenset(call.name for call in required),
            argument_constraints={call.name: call.arguments for call in required},
        )

    @staticmethod
    def _read_results(required, executions):
        by_name = {item.call.name: item for item in executions}
        results = {}
        for call in required:
            item = by_name.get(call.name)
            results[call.name] = (item.result if item and item.succeeded and isinstance(item.result, GatewayQueryResult)
                else GatewayQueryResult(capability=call.name, status="unavailable",
                    message="交易查询未完成，请稍后重试。", error_code=item.error_code if item else "TOOL_CALL_LIMIT",
                    retryable=bool(item and item.retryable)))
        return results

    def fact(self, name: str, authorization: str, **arguments) -> dict:
        return self._require_fact(self.read(name, authorization, **arguments))

    async def afact(self, name: str, authorization: str, **arguments) -> dict:
        return self._require_fact(await self.aread(name, authorization, **arguments))

    @staticmethod
    def _require_fact(result: GatewayQueryResult) -> dict:
        if not result.has_data or not isinstance(result.data, dict):
            raise PurchaseFactsError(result.message or "未取得实时交易信息。")
        return result.data

    @staticmethod
    def _preview_mode(intent):
        mode = intent.trade_type or "NORMAL"  # Legacy persisted ordinary workflows.
        user_coupon_id = None if intent.skip_coupon else intent.user_coupon_id
        if mode != "NORMAL" and intent.quantity != 1:
            raise PurchaseFactsError("当前拼团和秒杀每次只能购买1份，请重新明确购买数量。")
        if mode != "NORMAL" and user_coupon_id is not None:
            raise PurchaseFactsError("当前拼团和秒杀接口不支持叠加优惠券，请先明确不使用优惠券。")
        return mode, user_coupon_id

    @staticmethod
    def _seckill_package(intent, activity):
        if intent.package_id is not None and activity.get("packageId") != intent.package_id:
            raise PurchaseFactsError("秒杀活动与所选套餐不一致。")
        if activity.get("canBuy") is not True:
            raise PurchaseFactsError("秒杀活动当前不可购买，可能未开始、已结束或库存不足。")
        return activity.get("packageId")

    @tool_budgeted
    def preview(self, intent, authorization: str) -> dict:
        mode, coupon_id = self._preview_mode(intent)
        return self._preview(intent, mode, coupon_id, lambda name, **args: self.fact(name, authorization, **args))

    @tool_budgeted
    async def apreview(self, intent, authorization: str) -> dict:
        mode, coupon_id = self._preview_mode(intent)
        package_id = intent.package_id
        results = {}
        if mode == "SECKILL":
            activity = await self.aread("trade_get_seckill_activity", authorization, activity_id=intent.activity_id)
            package_id = self._seckill_package(intent, self._require_fact(activity))
            results["trade_get_seckill_activity"] = activity
        calls = [("trade_get_package_snapshot", {"package_id": package_id})]
        if mode == "GROUP_BUY":
            calls.append(("trade_get_group_buy_activity", {"package_id": package_id}))
            if intent.group_mode == "join":
                calls.append(("trade_get_group_buy_team", {"team_id": intent.team_id}))
        if mode == "NORMAL" and coupon_id is not None:
            calls.append(("trade_preview_normal_order", {
                "package_id": package_id, "quantity": intent.quantity, "user_coupon_id": coupon_id,
            }))
        results.update(await self.aread_many(calls, authorization))
        return self._preview(intent, mode, coupon_id, lambda name, **_args: self._require_fact(results[name]))

    def _preview(self, intent, mode, user_coupon_id, fact) -> dict:
        if mode == "SECKILL":
            activity = fact("trade_get_seckill_activity", activity_id=intent.activity_id)
            package_id = self._seckill_package(intent, activity)
            price = activity.get("seckillPrice")
            extra = {"activity_id": intent.activity_id, "valid_end_time": activity.get("validEndTime"),
                     "user_take_limit": activity.get("userTakeLimit"), "stock_note": "最终以提交时的库存预占结果为准。"}
        else:
            package_id = intent.package_id
            extra = {}
            if mode == "GROUP_BUY":
                activity = fact("trade_get_group_buy_activity", package_id=package_id)
                if intent.activity_id is not None and activity.get("activityId") != intent.activity_id:
                    raise PurchaseFactsError("当前拼团活动与指定活动不一致，请重新选择。")
                if activity.get("canBuy") is not True:
                    raise PurchaseFactsError("拼团活动当前不可购买。")
                price = activity.get("groupPrice")
                extra = {"activity_id": activity.get("activityId"), "group_mode": intent.group_mode,
                         "team_id": intent.team_id, "target_count": activity.get("targetCount"),
                         "valid_end_time": activity.get("validEndTime"), "group_note": "付款成功后仍需等待团队成团。"}
                if intent.group_mode == "join":
                    team = fact("trade_get_group_buy_team", team_id=intent.team_id)
                    if team.get("packageId") != package_id or team.get("activityId") != activity.get("activityId") or team.get("canJoin") is not True:
                        raise PurchaseFactsError("指定拼团队伍不匹配、已满或已过期，请重新选择。")
                    extra.update(remaining_count=team.get("remainingCount"), valid_end_time=team.get("validEndTime"))
        package = fact("trade_get_package_snapshot", package_id=package_id)
        if package.get("packageStatus") is not None and package["packageStatus"] != 1:
            raise PurchaseFactsError("套餐已下架或不可购买。")
        if mode == "NORMAL":
            price = package.get("price")
        if type(price) is not int or price < 0:
            raise PurchaseFactsError("实时购买价格无效，请稍后重试。")
        if price == 0:
            raise PurchaseFactsError("当前支付流程暂不支持零元订单，请重新选择购买方案。")
        if mode != "SECKILL" and isinstance(package.get("stock"), int) and package["stock"] < intent.quantity:
            raise PurchaseFactsError("当前套餐库存不足。")
        total = price * intent.quantity
        amounts = {"unit_price_cents": price, "estimated_total_cents": total,
                   "discount_amount_cents": 0, "payable_amount_cents": total, "user_coupon_id": None}
        if mode == "NORMAL" and user_coupon_id is not None:
            quote = fact("trade_preview_normal_order", package_id=package_id,
                         quantity=intent.quantity, user_coupon_id=user_coupon_id)
            amounts = _normal_quote(quote, intent.quantity, user_coupon_id)
        if mode == "NORMAL" and amounts["payable_amount_cents"] == 0:
            raise PurchaseFactsError("当前支付流程暂不支持零元订单，请重新选择优惠券或购买方案。")
        return {"trade_type": mode, "package_id": package_id, "package_name": package.get("packageName", ""),
                "quantity": intent.quantity, **amounts, "amount_note": "以提交时的交易服务校验为准。", **extra}

    def query(self, intent, authorization: str) -> GatewayQueryResult:
        name, args = self._query_call(intent)
        return self.read(name, authorization, **args)

    async def aquery(self, intent, authorization: str) -> GatewayQueryResult:
        name, args = self._query_call(intent)
        return await self.aread(name, authorization, **args)

    @staticmethod
    def _query_call(intent) -> tuple[str, dict]:
        if intent.request_no:
            return "trade_get_seckill_request", {"request_no": intent.request_no}
        if intent.pay_order_no:
            return "trade_get_payment", {"pay_order_no": intent.pay_order_no}
        if intent.query_kind == "seckill_activities":
            if intent.activity_id:
                return "trade_get_seckill_activity", {"activity_id": intent.activity_id}
            return "trade_list_seckill_activities", {"package_id": intent.package_id}
        if intent.query_kind == "group_activity":
            return "trade_get_group_buy_activity", {"package_id": intent.package_id}
        if intent.query_kind == "group_teams":
            return "trade_list_group_buy_teams", {"package_id": intent.package_id}
        if intent.order_id:
            return "trade_get_order", {"order_id": intent.order_id}
        return "trade_list_my_orders", {}

    def advise(self, intent, authorization: str) -> dict:
        quantity, coupon_id, auto_coupon, calls = self._advice_calls(intent)
        results = self.read_many(calls, authorization)
        return self._purchase_advice(intent, quantity, coupon_id, auto_coupon, results)

    async def aadvise(self, intent, authorization: str) -> dict:
        quantity, coupon_id, auto_coupon, calls = self._advice_calls(intent)
        results = await self.aread_many(calls, authorization)
        return self._purchase_advice(intent, quantity, coupon_id, auto_coupon, results)

    @staticmethod
    def _advice_calls(intent):
        quantity = intent.quantity or 1
        user_coupon_id = None if intent.skip_coupon else intent.user_coupon_id
        auto_coupon = not intent.skip_coupon and user_coupon_id is None
        calls = [
            ("trade_get_package_snapshot", {"package_id": intent.package_id}),
            ("trade_preview_normal_order", {"package_id": intent.package_id, "quantity": quantity,
                "user_coupon_id": user_coupon_id, "auto_coupon": auto_coupon}),
            ("trade_get_group_buy_activity", {"package_id": intent.package_id}),
            ("trade_list_group_buy_teams", {"package_id": intent.package_id}),
            ("trade_list_seckill_activities", {"package_id": intent.package_id}),
        ]
        return quantity, user_coupon_id, auto_coupon, calls

    @staticmethod
    def _purchase_advice(intent, quantity, user_coupon_id, auto_coupon, results):
        options = []
        package = results["trade_get_package_snapshot"]
        package_available = (package.has_data and isinstance(package.data, dict)
                             and package.data.get("packageStatus", 1) == 1)
        normal_note = ""
        normal = results["trade_preview_normal_order"]
        if package_available:
            if normal.has_data and isinstance(normal.data, dict):
                try:
                    quote = _normal_quote(normal.data, quantity, user_coupon_id, auto_coupon=auto_coupon)
                except PurchaseFactsError:
                    normal_note = "暂时无法核对普通购买应付金额。"
                else:
                    coupon_id = quote["user_coupon_id"]
                    message = f"普通下单套餐{intent.package_id}，数量{quantity}"
                    conditions = "当前应付金额，以确认时复核为准。"
                    if coupon_id is not None:
                        message += f"，使用优惠券{coupon_id}"
                        conditions = f"已计入优惠券优惠{quote['discount_amount_cents'] / 100:.2f}元。"
                    if quote["payable_amount_cents"] == 0:
                        normal_note = "普通购买应付金额为零，当前支付流程暂不支持零元订单。"
                    else:
                        options.append({"trade_type": "NORMAL", "price_cents": quote["payable_amount_cents"],
                                        "message": message, "conditions": conditions, **quote})
            elif type(package.data.get("stock")) is int and package.data["stock"] >= quantity:
                normal_note = ("指定优惠券当前无法用于普通购买，请核对适用范围、使用门槛和有效期。"
                               if user_coupon_id and normal.error_code == "TOOL_BUSINESS_REJECTED"
                               else "暂时无法核对普通购买应付金额。")
        group = results["trade_get_group_buy_activity"]
        group_available = (package_available and quantity == 1 and group.has_data and isinstance(group.data, dict)
                           and group.data.get("canBuy") is True and type(group.data.get("groupPrice")) is int)
        zero_activity_price = group_available and group.data["groupPrice"] == 0
        if group_available and group.data["groupPrice"] > 0:
            options.append({"trade_type": "GROUP_BUY", "price_cents": group.data["groupPrice"],
                "message": f"开团套餐{intent.package_id}，数量1", "conditions": "需要等待成团，不能保证今天可核销。"})
            teams = results["trade_list_group_buy_teams"]
            for team in (teams.data.get("teams", []) if teams.has_data and isinstance(teams.data, dict) else []):
                if team.get("canJoin") is True and team.get("packageId") == intent.package_id and team.get("activityId") == group.data.get("activityId"):
                    options.append({"trade_type": "GROUP_BUY", "price_cents": group.data["groupPrice"], "team_id": team["teamId"],
                        "message": f"参团套餐{intent.package_id}，数量1，团队{team['teamId']}",
                        "conditions": f"已有团队还剩{team.get('remainingCount')}个名额，截止{team.get('validEndTime')}；仍需等待成团。"})
        seckill = results["trade_list_seckill_activities"]
        activities = seckill.data.get("activities", []) if seckill.has_data and isinstance(seckill.data, dict) else []
        for activity in activities:
            if package_available and quantity == 1 and activity.get("packageId") == intent.package_id and activity.get("canBuy") is True and type(activity.get("seckillPrice")) is int:
                zero_activity_price = zero_activity_price or activity["seckillPrice"] == 0
                if activity["seckillPrice"] <= 0:
                    continue
                options.append({"trade_type": "SECKILL", "activity_id": activity["activityId"], "price_cents": activity["seckillPrice"],
                    "message": f"参加秒杀活动{activity['activityId']}，数量1", "conditions": "限购及库存以提交结果为准。"})
        for option in options:
            option["matches_preferences"] = ((intent.willing_to_wait is not False or option["trade_type"] != "GROUP_BUY")
                and (intent.budget_cents is None or option["price_cents"] <= intent.budget_cents))
        options.sort(key=lambda item: (not item["matches_preferences"], item["price_cents"]))
        coupon_note = "普通购买仅自动选用应付金额大于零的优惠券。" if auto_coupon else ""
        activity_note = "当前支付流程暂不支持零元活动订单。" if zero_activity_price else ""
        return {"options": options, "recommended": next((item for item in options if item["matches_preferences"]), None),
                "facts": {name: result.model_dump() for name, result in results.items()}, "previewOnly": True,
                "note": normal_note + coupon_note + activity_note + "拼团和秒杀使用活动价。所有购买均需确认。"}
