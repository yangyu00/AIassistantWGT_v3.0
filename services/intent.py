"""缴费 / 充值意图判定（业务规则，与匹配算法解耦）。"""
from typing import Optional, Tuple

from matchers.money_extractor import extract_money

ACTION_KEYWORDS = ("充", "缴", "交")
STRONG_ACTION_KEYWORDS = ("充值", "缴费")
TARGET_KEYWORDS = ("费", "话费")


def is_recharge_intent(text: str) -> Tuple[bool, Optional[str]]:
    """返回 (是否缴费意图, 解析出的金额)。金额抽取与兜底唯一来源为 matchers.money_extractor。"""
    if not text:
        return False, None
    has_action = any(word in text for word in ACTION_KEYWORDS)
    has_strong_action = any(word in text for word in STRONG_ACTION_KEYWORDS)
    has_target = any(word in text for word in TARGET_KEYWORDS)
    money = extract_money(text)
    if has_strong_action:
        return True, money
    if has_action and (has_target or money):
        return True, money
    return False, money
