"""请求采集：一次请求一行，每天一张 req_log_YYYYMMDD 表，最多保留 30 天。

选型：按天分表而非单表，便于按数据日整体查询与过期 DROP。
旁路写入已缓冲化：在线进程 `startup()` 后，`record_request` 只做内存 append（不读 .env、
不连 SQLite）、达批次阈值只置信号唤醒后台线程，绝不在请求线程（事件循环）里落库；
旁路启动失败后由 `disable()` 永久降级，主链路不再做任何 I/O；
未经 `startup()` 的离线调用（显式传 config）退化为单条同步写，保持脚本可用；
`read_day` 读取前先 flush 保证读到本进程最新数据，落库失败保留缓冲行并只记日志；
缓冲有界（_MAX_PENDING），连续失败时刷盘线程指数退避，超限丢弃并节流告警，不会因
落库故障把内存与错误日志拖爆。
只读查询用 `mode=ro` 连接，不执行 PRAGMA 与 DDL；过期表由在线进程启动 / 定时线程清理。
配置与 call_stat 同口径：只由 main.py / 自检入口显式注入 `settings["req_log"]`，
在线采集链路（collector）不反向 import app_config、不在函数内隐式回读根 .env
（缺 config 直接报错）；只读自检入口 req_log.__main__ 与 app_config 对齐，
二者不共享进程内状态。
"""
import atexit
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from src import timing as _TIMING
from src.log_util import safe_log
from src.sqlite_util import quote_identifier as _q

TABLE_PREFIX = "req_log_"
TABLE_PATTERN = re.compile(r"^req_log_(\d{8})$")
FIELDS = ("op_time", "req_time", "user_id", "question", "route_key")

# 数值唯一来源 src/timing.py；保留原模块级名字供用例与自检引用
_FLUSH_BATCH = _TIMING.REQ_LOG_FLUSH_BATCH
_FLUSH_INTERVAL_SEC = _TIMING.REQ_LOG_FLUSH_INTERVAL_SEC
_PURGE_INTERVAL_SEC = _TIMING.REQ_LOG_PURGE_INTERVAL_SEC
_MAX_PENDING = _TIMING.REQ_LOG_MAX_PENDING
_MAX_BACKOFF_SEC = _TIMING.REQ_LOG_MAX_BACKOFF_SEC
_DROP_WARN_INTERVAL_SEC = _TIMING.REQ_LOG_DROP_WARN_INTERVAL_SEC
_FLUSH_ERROR_LOG_INTERVAL_SEC = _TIMING.REQ_LOG_FLUSH_ERROR_LOG_INTERVAL_SEC

_BYPASS_DISABLED = False     # 旁路启动失败后置 True，主链路彻底不做 I/O


def _require_config(config: dict) -> dict:
    """离线退化分支守卫：显式传了 None 直接报错，不隐式回读根 .env。

    startup / list_expired / purge_expired / read_day 的签名已要求 config 必填；
    只有 record_request 的离线同步写分支可能拿到默认 None，故守卫只在那里调用。
    """
    if config is None:
        raise ValueError("请求采集需显式注入 settings['req_log']，不再隐式回落配置装配")
    return config


def table_name(day: str) -> str:
    return TABLE_PREFIX + day.replace("-", "")


def _connect(db_path: Path) -> sqlite3.Connection:
    from src.sqlite_util import configure_connection  # 入口函数内延迟加载

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    configure_connection(conn)
    return conn


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """只读连接：自检查询用，不建库、不执行 PRAGMA、不参与 DDL。"""
    return sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)


def _write_batch(config: dict, batch: List[tuple]) -> None:
    """把 (table, row) 批次按表分组，一次连接批量写入。表名由 table_name 生成，格式固定。"""
    grouped: Dict[str, List[tuple]] = {}
    for table, row in batch:
        grouped.setdefault(table, []).append(row)
    columns = ", ".join(_q(c) for c in FIELDS)
    placeholders = ", ".join("?" for _ in FIELDS)
    conn = _connect(config["DB_PATH"])
    try:
        for table, rows in grouped.items():
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {_q(table)} "
                f"({', '.join(f'{_q(c)} TEXT' for c in FIELDS)})"
            )
            conn.executemany(
                f"INSERT INTO {_q(table)} ({columns}) VALUES ({placeholders})", rows
            )
        conn.commit()
    finally:
        conn.close()


class RequestLogBuffer:
    """进程内采集缓冲：内存 append + 后台批量刷盘 + 定时过期清理。"""

    def __init__(self, config: dict):
        self.config = config
        self._lock = threading.Lock()
        self._pending: List[tuple] = []
        self._stop = threading.Event()
        self._flush_signal = threading.Event()   # 阈值命中时只置信号，由后台线程落库
        self._thread: Optional[threading.Thread] = None
        self._last_purge = time.monotonic()
        self._atexit_registered = False
        self._dropped = 0
        self._last_drop_warn = -_DROP_WARN_INTERVAL_SEC
        self._last_flush_error_log = -_FLUSH_ERROR_LOG_INTERVAL_SEC

    def _warn_dropped(self, total: int) -> None:
        now = time.monotonic()
        if now - self._last_drop_warn < _DROP_WARN_INTERVAL_SEC:
            return
        self._last_drop_warn = now
        safe_log("error", f"请求采集缓冲已达上限 {_MAX_PENDING}，累计丢弃 {total} 行"
                          f"（落库持续失败或写入过慢）")

    def _warn_flush_failure(self, exc: Exception) -> None:
        """连续落库失败时 ERROR 日志节流，避免故障期间日志随请求量膨胀。"""
        now = time.monotonic()
        if now - self._last_flush_error_log < _FLUSH_ERROR_LOG_INTERVAL_SEC:
            return
        self._last_flush_error_log = now
        safe_log("error", f"请求采集批量落库失败（已保留缓冲）：{type(exc).__name__}: {exc}")

    def append(self, table: str, row: tuple) -> None:
        with self._lock:
            if len(self._pending) >= _MAX_PENDING:
                self._dropped += 1     # 丢弃新行而非无限堆积，保护在线进程内存
                dropped, size = self._dropped, 0
            else:
                self._pending.append((table, row))
                dropped, size = 0, len(self._pending)
        if dropped > 0:
            self._warn_dropped(dropped)
            return
        if size >= _FLUSH_BATCH:
            self._flush_signal.set()   # 唤醒后台线程，不占事件循环

    def flush(self) -> None:
        """显式刷盘；失败把增量放回队首并抛出，供读取侧感知。"""
        with self._lock:
            batch, self._pending = self._pending, []
        if not batch:
            return
        try:
            _write_batch(self.config, batch)
        except Exception as exc:
            with self._lock:
                room = max(0, _MAX_PENDING - len(self._pending))
                self._pending[:0] = batch[:room]
                # room 通常远大于 batch 长度，直接相减会得到负数并触发荒谬的丢弃告警
                self._dropped += max(0, len(batch) - room)
                dropped = self._dropped
            if dropped > 0:
                self._warn_dropped(dropped)
            self._warn_flush_failure(exc)
            raise

    def safe_flush(self) -> None:
        try:
            self.flush()
        except Exception:
            pass  # 已在 flush 内记日志

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="req-log-flush", daemon=True)
        self._thread.start()
        if not self._atexit_registered:
            atexit.register(self.safe_flush)
            self._atexit_registered = True

    def _run(self) -> None:
        """唯一落库线程：阈值信号立即唤醒，否则定时；连续失败指数退避，顺带每小时清理过期表。"""
        failures = 0
        while not self._stop.is_set():
            wait_sec = min(_FLUSH_INTERVAL_SEC * (2 ** failures), _MAX_BACKOFF_SEC)
            if failures:
                # 连续失败期间严格退避：append() 达批次会不断 set 信号，若继续等
                # _flush_signal，退避会被立刻唤醒绕过，故障期反复重试并打日志。
                self._stop.wait(wait_sec)
                self._flush_signal.clear()
            else:
                self._flush_signal.wait(wait_sec)
                self._flush_signal.clear()
            if self._stop.is_set():
                break
            try:
                self.flush()          # 失败已在 flush 内记日志并回放，这里只推进退避
                failures = 0
            except Exception:
                failures = min(failures + 1, 8)
            if time.monotonic() - self._last_purge >= _PURGE_INTERVAL_SEC:
                self._last_purge = time.monotonic()
                try:
                    purge_expired(self.config)
                except Exception as exc:
                    safe_log("error", f"请求采集过期清理失败：{type(exc).__name__}: {exc}")

    def shutdown(self) -> None:
        self._stop.set()
        self._flush_signal.set()   # 立即唤醒等待中的刷盘线程
        if self._thread is not None:
            self._thread.join(timeout=5)
        # 注销 atexit，避免重复 lifespan 累积已停 buffer 的引用
        if self._atexit_registered:
            try:
                atexit.unregister(self.safe_flush)
            except Exception:
                pass
            self._atexit_registered = False
        self.safe_flush()


_BUFFER: Optional[RequestLogBuffer] = None
_BUFFER_LOCK = threading.Lock()


def _get_buffer() -> Optional[RequestLogBuffer]:
    with _BUFFER_LOCK:
        return _BUFFER


def _flush_pending() -> None:
    buf = _get_buffer()
    if buf is not None:
        buf.flush()


def disable() -> None:
    """旁路启动失败时调用：永久降级，主链路不再连库、不再打逐请求错误日志。"""
    global _BYPASS_DISABLED
    _BYPASS_DISABLED = True
    try:
        shutdown()   # 停已有线程并尝试刷净，异常由 safe_flush 收敛
    except Exception as exc:
        safe_log("warning", f"请求采集降级清理失败：{type(exc).__name__}: {exc}")


def startup(config: dict) -> None:
    global _BUFFER, _BYPASS_DISABLED
    cfg = config
    _BYPASS_DISABLED = False   # 显式重启旁路时解除降级
    purge_expired(cfg)
    with _BUFFER_LOCK:
        if _BUFFER is None:
            _BUFFER = RequestLogBuffer(cfg)
            _BUFFER.start()


def shutdown() -> None:
    """lifespan 关闭时刷净缓冲并停后台线程。"""
    global _BUFFER
    with _BUFFER_LOCK:
        buf, _BUFFER = _BUFFER, None
    if buf is not None:
        buf.shutdown()


def list_tables(db_path: Path) -> List[str]:
    path = Path(db_path)
    if not path.is_file():
        return []
    conn = _connect_ro(path)
    try:
        return [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                if TABLE_PATTERN.match(row[0])]
    finally:
        conn.close()


def list_expired(config: dict) -> List[str]:
    """只读计算过期表名单，不执行任何 DDL（供 --check 与 purge 复用）。"""
    cfg = config
    cutoff = (date.today() - timedelta(days=cfg["RETENTION_DAYS"])).strftime("%Y%m%d")
    return [t for t in list_tables(cfg["DB_PATH"])
            if TABLE_PATTERN.match(t).group(1) < cutoff]


def purge_expired(config: dict) -> int:
    """DROP 超过保留天数的按天表，返回删除张数。仅在线侧启动/定时线程调用。"""
    cfg = config
    _flush_pending()
    expired = list_expired(cfg)
    if not expired:
        return 0
    conn = _connect(cfg["DB_PATH"])
    try:
        with conn:
            for name in expired:
                conn.execute(f"DROP TABLE IF EXISTS {_q(name)}")
    finally:
        conn.close()
    safe_log("info", f"请求采集过期表清理：{len(expired)} 张（保留 {cfg['RETENTION_DAYS']} 天）")
    return len(expired)


def record_request(*, user_id: str = "", question: str = "", route_key: str = "",
                   config: dict = None) -> None:
    """一次请求写一行；表名按数据日（进程本地时间）。仅内存 append，异常只记日志。"""
    if _BYPASS_DISABLED:
        return
    try:
        now = datetime.now()
        day = date.today().isoformat()
        table = table_name(day)
        row = (day, now.strftime("%Y-%m-%d %H:%M:%S"), str(user_id or ""),
               str(question or ""), str(route_key or ""))
        buf = _get_buffer()
        if buf is None:
            # 未经 startup 的离线调用（显式 config）：退化为单条同步写，保持脚本可用。
            # 主链路不传 config 且 startup 失败已 disable，绝不会走到这里；
            # 显式传了 None 则由 _require_config 报错，不隐式回读根 .env。
            _write_batch(_require_config(config), [(table, row)])
        else:
            buf.append(table, row)
    except Exception as exc:
        safe_log("error", f"请求采集失败（不影响响应）：{type(exc).__name__}: {exc}")


def read_day(day: str, config: dict) -> List[Dict]:
    """非流式读取某数据日（自检 / 小数据量调用）；库损坏会暴露而不是静默返回空。"""
    cfg = config
    _flush_pending()   # 仅作用于本进程缓冲
    db_path = Path(cfg["DB_PATH"])
    if not db_path.is_file():
        return []
    conn = _connect_ro(db_path)
    try:
        cursor = conn.execute(
            f'SELECT {", ".join(_q(c) for c in FIELDS)} FROM {_q(table_name(day))}'
        )
        return [dict(zip(FIELDS, row)) for row in cursor]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        safe_log("error", f"请求采集读取失败：{exc}")
        raise
    finally:
        conn.close()
