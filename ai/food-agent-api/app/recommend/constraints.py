import re
from typing import Literal
from unicodedata import normalize

from pydantic import BaseModel, Field, model_validator

BudgetType = Literal["per_person", "total", "package", "unspecified"]


class BudgetConstraint(BaseModel):
    min_yuan: int | None = Field(default=None, ge=0, le=1_000_000)
    max_yuan: int | None = Field(default=None, ge=0, le=1_000_000)
    budget_type: BudgetType = "unspecified"

    @model_validator(mode="after")
    def validate_range(self) -> "BudgetConstraint":
        if (
            self.min_yuan is not None
            and self.max_yuan is not None
            and self.min_yuan > self.max_yuan
        ):
            raise ValueError("budget minimum must not exceed maximum")
        return self


_DIGITS = {character: value for value, character in enumerate("零一二三四五六七八九")}
_DIGITS.update({"〇": 0, "两": 2})
_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CHINESE_NUMERALS = "".join(_DIGITS) + "".join(_UNITS)
_NUMBER = rf"(?<![\d.{_CHINESE_NUMERALS}])(?:\d+|[{_CHINESE_NUMERALS}]+)(?![\d.])"
_MONEY = r"(?:元|块(?:钱)?|圆)"
_CURRENCY = r"(?:人民币|¥)"
_SCOPE = r"人均|每人|总预算|预算总额|总价|总共|一共|合计|套餐(?:预算|价格)?|预算"
_UPPER = r"不超过|别超过|不高于|最多|至多|上限|低于|少于"
_LOWER = r"不低于|最少|至少|高于|大于"
_UPPER_SUFFIX = r"以内|以下|封顶|左右"
_LOWER_SUFFIX = r"以上|起"
_RANGE_SEPARATOR = r"[-~–—到至]"
_BUDGET = re.compile(
    rf"(?:(?P<scope>{_SCOPE})\s*(?:预算)?\s*)?"
    rf"(?:[是为在约]|大约|大概)?\s*(?P<bound>{_UPPER}|{_LOWER})?\s*"
    rf"(?P<currency>{_CURRENCY})?\s*(?P<amount>(?<!-){_NUMBER})\s*(?P<unit>{_MONEY})?"
    rf"(?:\s*{_RANGE_SEPARATOR}\s*(?P<end_currency>{_CURRENCY})?\s*(?P<end>{_NUMBER})"
    rf"\s*(?P<end_unit>{_MONEY})?)?\s*(?P<suffix>{_UPPER_SUFFIX}|{_LOWER_SUFFIX})?"
)
BUDGET_CLEARED = re.compile(r"不限预算|预算不限|不限制预算|取消预算|不考虑预算")
_PARTY_SIZE = re.compile(
    rf"(?:(?P<count>{_NUMBER})(?:\s*{_RANGE_SEPARATOR}\s*(?P<end>{_NUMBER}))?"
    r"\s*(?:个)?人(?![均份元块])|(?P<named>单人|双人|俩人))"
)


def chinese_number(text: str) -> int:
    if text.isdecimal():
        return int(text) if len(text) <= 7 else 1_000_001
    if not any(unit in text for unit in _UNITS):
        return int("".join(str(_DIGITS[digit]) for digit in text)) if len(text) <= 7 else 1_000_001

    total = section = 0
    digit = None
    place = 10
    for character in text:
        if character in _DIGITS:
            digit = _DIGITS[character]
        else:
            place = _UNITS[character]
            if place == 10000:
                total += (section + (digit or 0) or 1) * place
                section = 0
            else:
                section += (digit if digit is not None else 1) * place
            digit = None
    if digit is not None:
        # 两百五 is 250; 两百零五 is 205.
        section += digit if text[-2] in "零〇" else digit * (place // 10)
    return total + section


def extract_budget(message: str) -> BudgetConstraint | None:
    if BUDGET_CLEARED.search(message):
        return None
    text = normalize("NFKC", message)
    text = re.sub(rf"({_SCOPE})\s*(?:从\s*{_NUMBER}\s*(?:{_MONEY})?\s*)?(?:改成|改为|调整为|换成)\s*", r"\1", text)
    found = None
    for match in _BUDGET.finditer(text):
        scope, bound, suffix = match["scope"], match["bound"], match["suffix"]
        has_currency = any(match[name] for name in ("currency", "unit", "end_currency", "end_unit"))
        scope_is_budget = scope and scope != "套餐"
        if not (scope_is_budget or has_currency or bound or suffix in {"以内", "以下", "封顶"}):
            continue
        trailing = match.string[match.end():].lstrip()
        if trailing.startswith(("券", "优惠", "红包", "返现")):
            continue
        leading = re.split(r"[,，。;；!！?？\n]", match.string[:match.start()])[-1].rstrip()
        if re.search(r"(?:不是|而非|不再是)(?:之前|原来|以前|上次)?(?:的)?\s*$", leading):
            continue
        if has_currency and not scope and leading.endswith(("满", "减")):
            continue
        if not has_currency and trailing.startswith(("人", "份", "分", "号", "件", "位")):
            continue
        amount = chinese_number(match["amount"])
        end = chinese_number(match["end"]) if match["end"] else None
        if amount > 1_000_000 or (end is not None and end > 1_000_000):
            continue
        if scope in {"人均", "每人"}:
            kind: BudgetType = "per_person"
        elif scope in {"总预算", "预算总额", "总价", "总共", "一共", "合计"}:
            kind = "total"
        elif (scope and scope.startswith("套餐")) or "套餐" in message:
            kind = "package"
        else:
            kind = "unspecified"
        if end is not None:
            minimum, maximum = sorted((amount, end))
        elif suffix in {"以上", "起"} or bound in {"不低于", "最少", "至少", "高于", "大于"}:
            minimum, maximum = amount, None
        else:
            minimum, maximum = None, amount
        found = BudgetConstraint(min_yuan=minimum, max_yuan=maximum, budget_type=kind)
    return found


def party_size_range(message: str) -> tuple[int, int] | None:
    normalized = normalize("NFKC", message)
    for match in reversed(list(_PARTY_SIZE.finditer(normalized))):
        size = chinese_number(match["count"]) if match["count"] else (1 if match["named"] == "单人" else 2)
        end = chinese_number(match["end"]) if match["end"] else size
        if 1 <= size <= end <= 100:
            return size, end
    return None


def extract_party_size(message: str) -> int | None:
    serving_range = party_size_range(message)
    if serving_range and serving_range[0] == serving_range[1]:
        return serving_range[0]
    return None
