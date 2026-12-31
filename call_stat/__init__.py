"""调用量统计包。包根零 I/O、零第三方依赖，靠共享 __getattr__ 延迟导出。"""
from src.lazy_export import make_getattr

# 只保留 main.py 实际消费的包级 API；__all__ 与 _EXPORTS 同源，由静态检查锁定。
_EXPORTS = {
    "startup": ("call_stat.counter", "startup"),
    "shutdown": ("call_stat.counter", "shutdown"),
    "disable": ("call_stat.counter", "disable"),
    "record_http": ("call_stat.counter", "record_http"),
    "record_business": ("call_stat.counter", "record_business"),
    "query_stat": ("call_stat.counter", "query_stat"),
}
__all__ = tuple(_EXPORTS)
__getattr__ = make_getattr(_EXPORTS)
