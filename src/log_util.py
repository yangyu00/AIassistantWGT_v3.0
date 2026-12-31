"""在线进程日志统一入口：按天轮转、INFO/ERROR 分文件、保留 7 天。

顶层零第三方依赖：loguru 只在 `configure_logging()` / `safe_log()` 内导入，
包根与配置装配期不会因缺 loguru 而失败。各模块统一走 `safe_log()` 或模块级
`logger` 代理，不再各写一份 try-loguru-fallback-print。
日志目录按 `__file__` 锚在项目根 log/，与启动 CWD 无关；日期切分取进程本地时间。
"""
import sys
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent.parent / "log"
RETENTION = "7 days"


class _LazyLogger:
    """把 logger.xxx 延迟到真正打日志时才导入 loguru。"""

    def __getattr__(self, name):
        from loguru import logger
        return getattr(logger, name)


logger = _LazyLogger()


def safe_log(level: str, msg: str) -> None:
    """统一日志出口：loguru 可用时走 logger，否则落 stderr；永不向外抛异常。"""
    try:
        getattr(logger, level)(msg)
    except Exception:
        print(f"[{level.upper()}] {msg}", file=sys.stderr)


def configure_logging(log_dir: Path = None):
    """注册日志 sink 并返回 logger。重复调用先 remove 再 add，保证幂等。"""
    from loguru import logger as _logger

    target = Path(log_dir) if log_dir else LOG_DIR
    target.mkdir(parents=True, exist_ok=True)
    _logger.remove()
    _logger.add(
        target / "INFO_{time:YYYY-MM-DD}.log",
        level="INFO",
        rotation="00:00",
        retention=RETENTION,
        encoding="utf-8",
        enqueue=False,
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level} | {name}:{line} | {message}",
    )
    _logger.add(
        target / "ERROR_{time:YYYY-MM-DD}.log",
        level="ERROR",
        rotation="00:00",
        retention=RETENTION,
        encoding="utf-8",
        enqueue=False,
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level} | {name}:{line} | {message}",
    )
    _logger.add(sys.stderr, level="INFO", format="{time:HH:mm:ss} | {level} | {message}")
    return _logger
