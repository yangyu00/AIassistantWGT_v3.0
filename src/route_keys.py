"""路由终点 key 的唯一声明处（纯标准库，零第三方依赖、零 I/O）。

services/routing.py、call_stat/business.py 与各业务 service 都从这里取常量；
tests/static 校验各份 re-export 与业务代码引用一致，不再靠注释同步维护。
ROUTE_KEYS 是 BUSINESS_KEYS 的同源别名，仅服务该结构自检，生产代码用 BUSINESS_KEYS。
"""
from typing import Tuple


class RouteKey:
    """一次请求只命中一个终点 key；分业务统计以此集合为准。"""

    SCRIPT = "script"                       # abilityCode=0 话术（已废弃）
    AI_PHONE = "ai_phone"                   # class=3 纯手机号
    AI_CLASS7 = "ai_class7"                 # class=7 特殊展位
    AI_CLASS1 = "ai_class1"                 # class=1 精准话术规则
    AI_EXACT = "ai_exact"                   # class=1 名称库精确匹配
    AI_RECHARGE = "ai_recharge"             # class=1 缴费/充值固定展位
    AI_FUZZY = "ai_fuzzy"                   # class=1/4 多路召回
    AI_FALLBACK = "ai_fallback"             # AI 助手兜底
    ARTICLE_HIT = "article_hit"             # class=2 宣发命中
    ARTICLE_FALLBACK = "article_fallback"   # 宣发兜底


BUSINESS_KEYS: Tuple[str, ...] = tuple(
    value for name, value in vars(RouteKey).items()
    if name.isupper() and not name.startswith("_")
)
ROUTE_KEYS = BUSINESS_KEYS
