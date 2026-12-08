"""Parse explicit commands and slots for user-facing shop and order operations."""

import re

from app.memory.entities import ID_PATTERNS

PRODUCT_ACTIONS = frozenset({"favorite_shop", "list_favorites", "review_order", "redeem_order"})
PRODUCT_FIELDS = {
    "favorite_shop": ("shop_id",),
    "review_order": ("order_id", "review_score", "review_content"),
    "redeem_order": ("order_id",),
}

_COMMANDS = {
    "list_favorites": r"(?:查看|查询|看看|列出)?\s*我的收藏(?:店铺|门店)?",
    "favorite_shop": r"收藏\s*(?:这家店|(?:店铺|商家|门店)(?:\s*(?:ID|编号|号))?)",
    "review_order": r"(?:评价\s*(?:这笔|这个)?\s*订单|(?:发布|提交)\s*评价)",
    "redeem_order": r"(?:到店|本地)?\s*核销\s*(?:一下)?\s*(?:(?:这笔|这个)\s*)?订单",
}
_PREFIX = r"\s*(?:(?:请|帮我|我要|我想)\s*)*"
_REVIEW_CONTENT = re.compile(r"(?:^|[，,；;\n])\s*(?:评价内容|内容)\s*[:：]\s*(.+)", re.S)


def split_review_content(message: str) -> tuple[str, str]:
    match = _REVIEW_CONTENT.search(message)
    return (message[:match.start()], message[match.start():]) if match else (message, "")


def parse_product_slots(message: str, previous: dict | None = None) -> dict | None:
    values = dict(previous or {})
    content = _REVIEW_CONTENT.search(message)
    command = message[:content.start()] if content else message
    action = values.get("action")
    if action not in PRODUCT_ACTIONS:
        if re.search(r"[?？]|怎么|如何|能否|可以吗|能不能|会不会|规则|条件", command):
            return None
        action = next((action for action, pattern in _COMMANDS.items()
                       if re.match(_PREFIX + pattern, command, re.I)), None)
        if action is None:
            return None
        values = {"action": action}
    if action == "list_favorites":
        return values

    if re.search(r"不要|先别|暂不|不用|不想|无需|还是|或者|取消本次", command):
        return {"action": "unknown"}

    fields = PRODUCT_FIELDS[action]
    target = "shop" if action == "favorite_shop" else "order"
    identifiers = {int(match.group(1)) for match in ID_PATTERNS[target].finditer(command)}
    if len(identifiers) > 1:
        return {"action": "unknown"}
    identifier = next(iter(identifiers), None)
    if identifier is None and not values.get(fields[0]) and re.fullmatch(r"\s*\d{1,19}\s*", command):
        identifier = int(command)
    if identifier is not None:
        values[fields[0]] = identifier if 0 < identifier <= 2**63 - 1 else None
    if action == "review_order":
        score = re.search(r"(?:评分\s*[:：]?\s*([1-5])(?![\d.])|(?<![\d.])([1-5])\s*分)", command)
        if score:
            values["review_score"] = int(score.group(1) or score.group(2))
        if content:
            body = content.group(1).strip()
            values["review_content"] = body if 0 < len(body) <= 500 else None
    return values
