"""进程内调用量计数器：缓冲落库 + Startup/Shutdown 生命周期。

- callCount 是 HTTP 访问次数（含 GET /api/callStat 自身），分业务合计是主链路命中次数；
- 一次请求只计一个终点 key；GET 自身计入总量但不产生分业务计数；
- 计数在请求 finally 阶段发生，本次查询返回值不含本次请求。

耐久性：除阈值触发外，后台线程定时刷盘 + lifespan shutdown + atexit 兜底；
同一后台线程每小时清理 365 天前的按天统计行，避免两张表长期无界增长。
落库失败把增量放回有界缓冲（_MAX_BUFFERED_INCREMENTS，超限丢弃并节流告警）并只记日志，
异常绝不外溢到主链路。
旁路启动失败时由 main.py 调 disable() 永久降级：record_* 直接返回、query_stat
抛错由接口收敛为统计形状，避免没有刷盘线程时增量永久滞留内存。
"""
import atexit
import threading
import time
from datetime import date, datetime
from typing import Dict, Optional, Tuple

from call_stat.business import BUSINESS_KEYS
from call_stat.storage import StatStorage
from src import timing as _TIMING
from src.log_util import safe_log

# 数值唯一来源 src/timing.py；保留原模块级名字供用例与自检引用
_FLUSH_INTERVAL_SEC = _TIMING.CALL_STAT_FLUSH_INTERVAL_SEC  # 定时刷盘间隔
_PRUNE_INTERVAL_SEC = _TIMING.CALL_STAT_PRUNE_INTERVAL_SEC  # 后台线程清理间隔
_RETENTION_DAYS = _TIMING.CALL_STAT_RETENTION_DAYS         # 按天统计保留天数（不进 .env）
_FLUSH_ERROR_LOG_INTERVAL_SEC = _TIMING.CALL_STAT_FLUSH_ERROR_LOG_INTERVAL_SEC
# 落库持续失败时缓冲增量的上界（对齐 req_log 的 _MAX_PENDING）：只回放不设限会让
# 统计侧在磁盘故障期随请求量无限堆积，与采集侧的有界缓冲行为不一致。
_MAX_BUFFERED_INCREMENTS = 10000


class CallCounter:
    def __init__(self, config: dict = None):
        if config is None:
            raise ValueError("CallCounter 需由 lifespan 注入 settings['call_stat']")
        self.config = config
        self.storage = StatStorage(self.config["DB_PATH"])
        self.threshold = self.config["FLUSH_THRESHOLD"]
        self._lock = threading.Lock()
        self._total: Dict[str, int] = {}
        self._business: Dict[Tuple[str, str], int] = {}
        self._stop = threading.Event()
        self._flush_signal = threading.Event()   # 阈值命中时只置信号，由后台线程落库
        self._flush_thread: Optional[threading.Thread] = None
        self._atexit_registered = False
        self._last_flush_error_log = -_FLUSH_ERROR_LOG_INTERVAL_SEC

    @staticmethod
    def _today() -> str:
        # 按天计数取进程本地时间，容器固化 TZ=Asia/Shanghai
        return date.today().isoformat()

    def startup(self) -> None:
        self.storage.startup()
        day = self._today()
        total, _ = self.storage.read_day(day)
        safe_log("info", f"[call_stat] startup：当天已落库基数 callCount={total}；"
                         f"启动定时刷盘（{_FLUSH_INTERVAL_SEC}s）")
        if self._flush_thread is None:
            self._stop.clear()
            self._flush_thread = threading.Thread(
                target=self._periodic_flush, name="call-stat-flush", daemon=True)
            self._flush_thread.start()
        if not self._atexit_registered:
            atexit.register(self.safe_flush)
            self._atexit_registered = True

    def _periodic_flush(self) -> None:
        """唯一落库线程：阈值信号立即唤醒，否则 5s 定时；请求线程永不在此落库。"""
        last_prune = time.monotonic()
        while not self._stop.is_set():
            self._flush_signal.wait(_FLUSH_INTERVAL_SEC)
            self._flush_signal.clear()
            if self._stop.is_set():
                break
            self.safe_flush()
            if time.monotonic() - last_prune >= _PRUNE_INTERVAL_SEC:
                last_prune = time.monotonic()
                try:
                    removed = self.storage.prune(_RETENTION_DAYS)
                    if removed:
                        safe_log("info", f"[call_stat] 过期统计清理：{removed} 行"
                                         f"（保留 {_RETENTION_DAYS} 天）")
                except Exception as exc:
                    safe_log("warning", f"[call_stat] 过期统计清理失败："
                                        f"{type(exc).__name__}: {exc}")

    def _buffered_count(self) -> int:
        return sum(self._total.values()) + sum(self._business.values())

    def _add_total(self, day: str) -> None:
        with self._lock:
            self._total[day] = self._total.get(day, 0) + 1
            need_flush = self._buffered_count() >= self.threshold
        if need_flush:
            self._flush_signal.set()   # 唤醒后台线程，不占事件循环

    def _add_business(self, day: str, key: str) -> None:
        with self._lock:
            self._business[(day, key)] = self._business.get((day, key), 0) + 1
            need_flush = self._buffered_count() >= self.threshold
        if need_flush:
            self._flush_signal.set()   # 唤醒后台线程，不占事件循环

    def record_http(self) -> None:
        self._add_total(self._today())

    def record_business(self, key: str) -> None:
        if key not in BUSINESS_KEYS:
            raise ValueError(f"未知业务 key: {key}")
        self._add_business(self._today(), key)

    def _trim_buffer(self) -> int:
        """调用方已持 _lock：把缓冲压回 _MAX_BUFFERED_INCREMENTS，返回丢弃增量数。"""
        over = self._buffered_count() - _MAX_BUFFERED_INCREMENTS
        if over <= 0:
            return 0
        dropped = 0
        for mapping in (self._total, self._business):
            for key in list(mapping):
                if dropped >= over:
                    break
                take = min(mapping[key], over - dropped)
                mapping[key] -= take
                dropped += take
                if mapping[key] <= 0:
                    del mapping[key]
        return dropped

    def flush(self) -> None:
        """把不足阈值的尾部增量补齐落库（shutdown / query / 定时调用）。"""
        with self._lock:
            total, business = dict(self._total), dict(self._business)
            self._total.clear()
            self._business.clear()
        if total or business:
            try:
                self.storage.apply_delta(total, business)
            except Exception as exc:
                # 失败放回缓冲，不丢计数；下次定时/查询/shutdown 会重试
                with self._lock:
                    for day, count in total.items():
                        self._total[day] = self._total.get(day, 0) + count
                    for key, count in business.items():
                        self._business[key] = self._business.get(key, 0) + count
                    dropped = self._trim_buffer()
                now = time.monotonic()
                if now - self._last_flush_error_log >= _FLUSH_ERROR_LOG_INTERVAL_SEC:
                    self._last_flush_error_log = now
                    safe_log("warning", f"[call_stat] 落库失败（{type(exc).__name__}: {exc}），"
                                        "增量已放回缓冲")
                    if dropped:
                        safe_log("warning",
                                 f"[call_stat] 缓冲达上限 {_MAX_BUFFERED_INCREMENTS}，"
                                 f"本轮丢弃 {dropped} 条增量（与采集侧一致的有界策略）")
                raise

    def safe_flush(self) -> None:
        """旁路入口专用：任何异常都只记日志，不影响业务响应。"""
        try:
            self.flush()
        except Exception:
            pass

    def shutdown(self) -> None:
        self._stop.set()
        self._flush_signal.set()   # 立即唤醒等待中的刷盘线程，避免 join 空等
        if self._flush_thread is not None:
            self._flush_thread.join(timeout=5)
            self._flush_thread = None
        self.safe_flush()

    @staticmethod
    def _validate(day: Optional[str], month: Optional[str], business: Optional[str]) -> None:
        if (day is None) == (month is None):
            raise ValueError("必须且只能提供 date 或 month 之一")
        if day is not None:
            try:
                datetime.strptime(day, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("date 格式须为 YYYY-MM-DD") from exc
        if month is not None:
            try:
                datetime.strptime(month, "%Y-%m")
            except ValueError as exc:
                raise ValueError("month 格式须为 YYYY-MM") from exc
        if business is not None and business not in BUSINESS_KEYS:
            raise ValueError(f"未知 business: {business}")

    def query(self, day: str = None, month: str = None, business: str = None) -> dict:
        self._validate(day, month, business)
        # 落库失败时降级读已落库数据，不让统计接口的响应形状崩掉
        self.safe_flush()
        return self.storage.query(day=day, month=month, business=business)


_COUNTER: Optional[CallCounter] = None
_COUNTER_LOCK = threading.Lock()
_DISABLED = False


def get_counter(config: dict = None) -> CallCounter:
    global _COUNTER
    with _COUNTER_LOCK:
        if _DISABLED:
            raise RuntimeError("调用量统计旁路已降级为不可用")
        if _COUNTER is None:
            # 不再隐式构造一个没有刷盘线程的 counter：那会让增量永久滞留内存，
            # 与「旁路启动失败显式 disable」的状态机设计冲突。
            if config is None:
                raise RuntimeError("调用量统计旁路未 startup，拒绝在无刷盘线程时累计增量")
            _COUNTER = CallCounter(config)
        return _COUNTER


def disable() -> None:
    """旁路启动失败时调用：永久降级，不再累计无刷盘线程消费的内存增量。"""
    global _COUNTER, _DISABLED
    with _COUNTER_LOCK:
        _DISABLED = True
        counter, _COUNTER = _COUNTER, None
    if counter is not None:
        try:
            counter.shutdown()   # 停已有线程并尝试刷净已有增量，异常自行收敛
        except Exception as exc:
            safe_log("warning", f"[call_stat] 降级清理失败：{type(exc).__name__}: {exc}")


def startup(config: dict = None) -> None:
    """lifespan 必须显式传入 settings["call_stat"]；不再隐式回落读配置装配。"""
    if not _DISABLED:
        get_counter(config).startup()


def shutdown() -> None:
    if _DISABLED:
        return
    get_counter().shutdown()


def record_http() -> None:
    if _DISABLED:
        return
    get_counter().record_http()


def record_business(key: str) -> None:
    if _DISABLED:
        return
    get_counter().record_business(key)


def query_stat(day: str = None, month: str = None, business: str = None) -> dict:
    if _DISABLED:
        # 统一由 main.py 收敛为 {code:1,msg:"统计查询失败",result:null}
        raise RuntimeError("调用量统计旁路不可用")
    return get_counter().query(day=day, month=month, business=business)
