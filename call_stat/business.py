"""分业务统计 key 声明：re-export src/route_keys.py，不再维护第二份常量。

业务 key 不进 .env 配置；tests/selfcheck.py 校验 re-export 与业务代码引用一致。
"""
from src.route_keys import BUSINESS_KEYS

__all__ = ["BUSINESS_KEYS"]
