"""请求采集日志包。包根零 I/O、零第三方依赖，靠共享 __getattr__ 延迟导出。"""
from src.lazy_export import make_getattr

# 只保留 main.py 实际消费的包级 API；__all__ 与 _EXPORTS 同源，由静态检查锁定。
_EXPORTS = {
    "startup": ("req_log.collector", "startup"),
    "shutdown": ("req_log.collector", "shutdown"),
    "disable": ("req_log.collector", "disable"),
    "record_request": ("req_log.collector", "record_request"),
}
__all__ = tuple(_EXPORTS)
__getattr__ = make_getattr(_EXPORTS)
