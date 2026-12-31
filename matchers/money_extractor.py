"""缴费 / 充值场景金额抽取（专用规则，纯标准库）。

历史实现是从财经语料迁移来的通用金额引擎（多币种、模糊金额、范围补全、
grid_search 子串搜索），约 1100 行、占全仓 Python 代码近三成，而本服务只需要
从「交400话费」这类短句里取一个整数金额填 `other.money`。通用引擎还带有一批
从未使用的 email / IP / 身份证 pattern 与死代码，且每次调用重新编译正则。

本版收敛为单一职责：按固定优先级取首个确定金额，返回整数字符串；无金额返回 None。
行为由 `tests/selfcheck.py` 的表驱动用例锁定；兜底正则只在此处声明一份，
`services/intent.py` 不再维护第二份字面量。
"""
import re
from typing import Optional

# 唯一声明：动作词 / 货币符号 + 1~4 位阿拉伯数字（交400话费 / 充值100 / ￥50）
FALLBACK_MONEY_PATTERN = re.compile(r"(?:充值|充|交|缴费|￥|¥)\s*(\d{1,4})")
# 无动作词时，阿拉伯数字必须带确定单位且限 1~4 位（避免把 11 位手机号误抽为金额）
_DIGIT_WITH_UNIT = re.compile(r"(?<!\d)(\d{1,4})\s*(?:块钱|块|元|圆)(?!\d)")
# 中文数字金额：只认「元 / 圆 / 块钱」为确定单位；单字「块」在口语里多为模糊金额，不抽
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_CN_MONEY = re.compile(
    r"([零〇一二两三四五六七八九十拾百佰千仟]{1,4})\s*(?:块钱|元|圆)"
)


def _parse_cn_number(text: str) -> Optional[int]:
    """解析「五十 / 一百零八 / 三千五百」这类简短中文数字，非法串返回 None。"""
    total, pending, seen = 0, 0, False
    for ch in text:
        if ch in _CN_DIGITS:
            pending = _CN_DIGITS[ch]
            seen = True
        elif ch in _CN_UNITS:
            total += (pending or 1) * _CN_UNITS[ch]
            pending = 0
            seen = True
        else:
            return None
    return total + pending if seen else None


def extract_money(question: str) -> Optional[str]:
    """取首个确定金额的整数字符串；无金额返回 None。

    优先级：动作词/￥ + 数字 → 数字 + 单位 → 中文数字 + 单位。
    纯标准库正则，不吞异常：解析问题应暴露给调用方的异常防护，而不是静默降级。
    """
    if not question:
        return None
    text = str(question)

    hit = FALLBACK_MONEY_PATTERN.search(text)
    if hit:
        return str(int(hit.group(1)))

    hit = _DIGIT_WITH_UNIT.search(text)
    if hit:
        return str(int(hit.group(1)))

    hit = _CN_MONEY.search(text)
    if hit:
        num = _parse_cn_number(hit.group(1))
        if num is not None and num > 0:
            return str(num)
    return None
