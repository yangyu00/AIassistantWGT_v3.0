"""路由终点声明（统一 re-export src/route_keys.py 的唯一声明）。

一次请求只命中一个终点 key；分业务统计以 BUSINESS_KEYS 为准。
业务代码一律引用 RouteKey.*，不再出现裸 key 字面量。
BUSINESS_KEYS / ROUTE_KEYS 的 re-export 仅由 tests/static 的自检消费，
用于锁住「唯一声明」这一结构不变量，生产链路不依赖这两个名字。
"""
from typing import NamedTuple

from models.dtos import ChatResponseDTO
from src.route_keys import BUSINESS_KEYS, ROUTE_KEYS, RouteKey

__all__ = ["RouteHit", "RouteKey", "BUSINESS_KEYS", "ROUTE_KEYS"]


class RouteHit(NamedTuple):
    key: str
    response: ChatResponseDTO
