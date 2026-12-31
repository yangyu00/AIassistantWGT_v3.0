"""包根延迟导出的共享实现（纯标准库，零第三方依赖）。

`call_stat` / `req_log` 因 main.py 直接调包级 API 需要 `__getattr__` 转发层；
转发逻辑完全同构，抽到这里避免两个包各写一份。
"""
from importlib import import_module


def make_getattr(exports: dict):
    """按 {导出名: (模块, 属性)} 生成 __getattr__；首次访问才 import 目标模块。"""
    def __getattr__(name):
        if name in exports:
            module, attr = exports[name]
            return getattr(import_module(module), attr)
        raise AttributeError(name)
    return __getattr__
