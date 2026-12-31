"""AI 助手服务：按顺序命中即返回（顺序与原始实现一致）。

1 手机号抽取与剥离 → 2 纯手机号 → 3 class7 规则 → 4 class1 精准规则 →
5 名称库精确匹配 → 6 缴费/充值意图 → 7 多路召回 + 重排序 → 8 兜底。
重计算放线程池，不阻塞事件循环；线程池由 ServiceContainer 统一关闭。

召回治理：
- 有界 LRU 缓存：同一 (rest, top_k) 直接复用结果，不进线程池；
- 两层背压：asyncio.Semaphore 限制「排队 + 执行」的协程数，另外按线程池里
  **真实未完成任务数**（_inflight）挡住新提交，超时协程虽会释放信号量，其底层
  任务仍在跑，单靠信号量会低估占用；
- 可取消提交：用 executor.submit + asyncio.wrap_future 取代 run_in_executor，
  wait_for 超时会把 cancel 传播到 concurrent.futures.Future，排队中尚未开始的任务
  能被真正摘出线程池队列，不再只留一条「不可强制取消」的注释；
- 熔断器：连续超时达阈值后打开，冷却期内直接快速失败（不再提交线程池），
  半开只放行一个探测，避免超时后在途任务仍持续占满槽位造成命中率断崖。
"""
import asyncio
import threading
import time
from collections import OrderedDict
from concurrent.futures import Executor
from functools import partial
from typing import List, Optional, Tuple

from matchers.rule_matcher import RuleMatcher
from matchers.text_clean import extract_and_clean_phone
from matchers.vector_matcher import VectorMatcher
from models.dtos import OtherInfo
from services.intent import is_recharge_intent
from services.response_builder import success_response
from services.routing import RouteHit, RouteKey
from src.log_util import safe_log
from src.timing import RECALL_TIMEOUT_SEC

# 保留模块级名字：生产值唯一来源是 src/timing.py，用例可临时覆盖缩短时长
_RECALL_TIMEOUT_SEC = RECALL_TIMEOUT_SEC


class _CircuitBreaker:
    """连续失败达阈值即打开；冷却后只放行一个探测，成功后复位。"""

    def __init__(self, threshold: int, cooldown_sec: float):
        self.threshold = max(1, threshold)
        self.cooldown = max(0.1, cooldown_sec)
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: Optional[float] = None
        self._probe_inflight = False
        self._degraded = 0          # 累计「熔断快速失败 / 背压拒绝 / 召回异常」次数

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            if time.monotonic() - self._opened_at < self.cooldown:
                self._degraded += 1
                return False
            if self._probe_inflight:
                self._degraded += 1
                return False
            self._probe_inflight = True
            return True

    def on_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probe_inflight = False

    def on_failure(self) -> None:
        with self._lock:
            self._probe_inflight = False
            self._degraded += 1
            self._failures += 1
            if self._failures >= self.threshold:
                self._opened_at = time.monotonic()
                safe_log("warning", f"[recall] 连续 {self._failures} 次召回超时/失败，"
                                    f"熔断 {self.cooldown:.1f}s，期间直接走兜底")

    def on_backpressure(self) -> None:
        """线程池在途任务已满时的拒绝只记降级量，不误加连续失败计数触发误熔断。"""
        with self._lock:
            self._degraded += 1

    def adopt(self, other: "_CircuitBreaker") -> None:
        """热重载时承接旧容器的熔断状态（含降级计数），但绝不承接半开探测标志。"""
        with other._lock:
            snap = (other._failures, other._opened_at, other._degraded)
        with self._lock:
            self._failures, self._opened_at, self._degraded = snap
            # 旧容器放行的半开探测跑在旧线程池里，新容器没有任何任务会调用
            # on_success/on_failure 去清 _probe_inflight。若继承该 True，冷却期后
            # allow() 会永远返回 False，语义/模糊召回静默失效，且后续每次 reload
            # 都从卡死的容器继续继承，只能重启进程恢复。
            self._probe_inflight = False

    def degraded(self) -> int:
        with self._lock:
            return self._degraded

    def state(self) -> dict:
        with self._lock:
            return {"open": self._opened_at is not None,
                    "failures": self._failures,
                    "cooldown_sec": self.cooldown,
                    "degraded_requests": self._degraded}


class AssistantService:
    def __init__(self, *, class7_matcher: RuleMatcher, class1_matcher: RuleMatcher,
                 vector_matcher: VectorMatcher, config: dict, executor: Executor):
        self.class7 = class7_matcher
        self.class1 = class1_matcher
        self.vector = vector_matcher
        self.config = config
        self.executor = executor
        # 有界并发：线程池队列本身无上限，洪峰时靠信号量挡住排队，超时覆盖排队+执行
        # 默认值与合法区间的唯一来源是 app_config.load_settings()["services"]，
        # 这里不再写第二份 .get(..., 默认值) 回落，缺键直接暴露装配错误。
        self.recall_limit = max(4, int(config["EXECUTOR_MAX_WORKERS"]))
        self._recall_slots = asyncio.Semaphore(self.recall_limit)
        self.cache_size = max(0, int(config["RECALL_CACHE_SIZE"]))
        self._cache: "OrderedDict[Tuple[str, int], Tuple[str, ...]]" = OrderedDict()
        self._cache_lock = threading.Lock()
        # 线程池真实在途任务数：由底层 Future 的 done_callback 递减，协程被 cancel
        # 不会提前抹掉仍在运行的任务，供背压判断与 summary 观测。
        self._inflight = 0
        self._inflight_lock = threading.Lock()
        self.breaker = _CircuitBreaker(
            int(config["RECALL_BREAKER_FAILURES"]),
            float(config["RECALL_BREAKER_COOLDOWN_SEC"]),
        )

    def inflight(self) -> int:
        with self._inflight_lock:
            return self._inflight

    @staticmethod
    def _hit(key: str, question: str, answer: str, class_type: int,
             other: dict, type_val: str = "success", msg: str = "success") -> RouteHit:
        return RouteHit(key, success_response(
            question, answer, type_val, class_type, OtherInfo(**other), msg=msg,
        ))

    def _cache_get(self, key: Tuple[str, int]):
        if not self.cache_size:
            return None
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
            return hit

    def _cache_put(self, key: Tuple[str, int], rule_ids: List[str]) -> None:
        if not self.cache_size:
            return
        with self._cache_lock:
            self._cache[key] = tuple(rule_ids)
            self._cache.move_to_end(key)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)

    def adopt_protection_state(self, other: "AssistantService") -> None:
        """热重载时只承接旧容器的熔断状态；召回 LRU 缓存必须随新容器重建。

        缓存键只有 (rest, top_k)，不含知识库版本。迁移缓存会让换库后的新容器继续
        返回旧知识库算出的规则 ID，直到该键被 LRU 淘汰，属于静默错答。故此处刻意
        不迁移缓存，只保留熔断状态（连续失败计数 / 冷却窗口 / 降级计数），且熔断态
        本身也不承接半开探测标志（见 _CircuitBreaker.adopt），避免保护态变成死锁。
        """
        self.breaker.adopt(other.breaker)

    def _submit_recall(self, rest: str):
        """提交并把底层 Future 转成可取消的 asyncio Future；在途数由真实完成回调收敛。"""
        loop = asyncio.get_running_loop()
        cf = self.executor.submit(
            partial(self.vector.fuzzy_match, rest, self.config["FUZZY_TOP_K"]))
        with self._inflight_lock:
            self._inflight += 1

        def _done(_future):
            with self._inflight_lock:
                self._inflight -= 1

        cf.add_done_callback(_done)
        # wrap_future 会把 asyncio 侧的 cancel 传播给 cf：排队未启动的任务得以取消
        return asyncio.wrap_future(cf, loop=loop)

    async def _recall_ids(self, rest: str) -> List[str]:
        """缓存 → 在途背压 → 熔断 → 有界提交，超时/异常统一由熔断器记账后走兜底。"""
        top_k = self.config["FUZZY_TOP_K"]
        key = (rest, top_k)
        cached = self._cache_get(key)
        if cached is not None:
            return list(cached)
        # 超时协程已释放信号量但其线程任务仍在跑（或排队），用真实在途数补上这一层
        if self.inflight() >= self.recall_limit:
            self.breaker.on_backpressure()
            return []
        if not self.breaker.allow():
            return []
        try:
            rule_ids = await asyncio.wait_for(self._recall(rest), timeout=_RECALL_TIMEOUT_SEC)
        except Exception as exc:
            # TimeoutError / 线程池内异常都记一次失败，不外溢到编排
            safe_log("warning", f"[recall] 召回失败（{type(exc).__name__}），本次走兜底")
            self.breaker.on_failure()
            return []
        self.breaker.on_success()
        self._cache_put(key, rule_ids)
        return rule_ids

    async def search(self, question: str, phonenum: Optional[str]) -> RouteHit:
        # 1. 手机号抽取：other.phoneNumber 优先问句里的号码，否则取请求 phonenum
        clean_phones, rest = extract_and_clean_phone(question)
        other = {"phoneNumber": clean_phones[0] if clean_phones else phonenum}

        if clean_phones and not rest:
            return self._hit(RouteKey.AI_PHONE, question, clean_phones[0], 3, other, "电话号")

        rule_id = self.class7.match(rest)
        if rule_id:
            return self._hit(RouteKey.AI_CLASS7, question, rule_id, 7, other)

        rule_id = self.class1.match(rest)
        if rule_id:
            return self._hit(RouteKey.AI_CLASS1, question, rule_id, 1, other)

        rule_id = self.vector.exact_match(rest)
        if rule_id:
            return self._hit(RouteKey.AI_EXACT, question, rule_id, 1, other)

        is_recharge, money = is_recharge_intent(rest)
        other["money"] = money
        if is_recharge:
            return self._hit(RouteKey.AI_RECHARGE, question, self.config["RECHARGE_SLOT_ID"], 1, other)

        rule_ids = await self._recall_ids(rest)
        if rule_ids:
            class_type = 4 if len(rule_ids) > 1 else 1
            return self._hit(RouteKey.AI_FUZZY, question, ",".join(rule_ids), class_type, other)

        text = "很抱歉，未匹配到相关业务"
        return RouteHit(RouteKey.AI_FALLBACK, success_response(question, text, "success", 1, None, msg=text))

    async def _recall(self, rest: str):
        """排队与执行一起受 2s 超时约束；超时会释放信号量并取消尚未启动的底层任务。"""
        async with self._recall_slots:
            return await self._submit_recall(rest)
