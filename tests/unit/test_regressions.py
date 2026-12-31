"""本轮修复的回归用例：熔断态继承、超时排队任务取消、语义资源进程级复用。

由 tests/selfcheck.py 自动发现，无需登记模块清单。
"""
import asyncio
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.unit.helpers import eq


def test_adopt_clears_probe_inflight():
    """旧容器放行的半开探测不得被新容器继承，否则冷却后永久拒绝放行。"""
    from services.assistant_service import _CircuitBreaker

    old = _CircuitBreaker(2, 0.1)
    old.on_failure()
    old.on_failure()
    time.sleep(0.15)
    assert old.allow() is True, "先放行一个在途探测，但不回调 success/failure"
    new = _CircuitBreaker(2, 0.1)
    new.adopt(old)
    eq(new.state()["failures"], 2, "连续失败计数仍应承接")
    time.sleep(0.15)
    assert new.allow() is True, "新容器必须能重新半开探测"
    assert new.allow() is False, "半开仍只放行一个探测"
    new.on_success()
    assert new.state()["open"] is False


def test_recall_timeout_cancels_queued_task():
    """超时 cancel 传播到 concurrent.futures.Future：排队任务被摘出，在途数收敛。"""
    import services.assistant_service as am
    from matchers.rule_matcher import RuleMatcher
    from services.assistant_service import AssistantService

    class CountingVec:
        def __init__(self):
            self.calls = 0

        def fuzzy_match(self, question, top_k):
            self.calls += 1
            return []

    gate = threading.Event()
    v = CountingVec()
    cfg = {"RECHARGE_SLOT_ID": "x", "FUZZY_TOP_K": 10, "EXECUTOR_MAX_WORKERS": 4,
           "RECALL_CACHE_SIZE": 0, "RECALL_BREAKER_FAILURES": 10,
           "RECALL_BREAKER_COOLDOWN_SEC": 0.1}
    original = am._RECALL_TIMEOUT_SEC
    am._RECALL_TIMEOUT_SEC = 0.05
    try:
        with ThreadPoolExecutor(max_workers=1) as ex:
            blocker = ex.submit(lambda: gate.wait(5))  # 占住唯一线程
            svc = AssistantService(class7_matcher=RuleMatcher([]),
                                   class1_matcher=RuleMatcher([]),
                                   vector_matcher=v, config=cfg, executor=ex)

            async def run():
                return await svc._recall_ids("排队问题")

            eq(asyncio.run(run()), [], "超时应走兜底")
            for _ in range(100):
                if svc.inflight() == 0:
                    break
                time.sleep(0.01)
            eq(svc.inflight(), 0, "被取消的排队任务不应留在在途计数里")
            gate.set()
            blocker.result(timeout=5)
            time.sleep(0.05)
            eq(v.calls, 0, "排队任务应被取消，未执行 fuzzy_match")
    finally:
        gate.set()
        am._RECALL_TIMEOUT_SEC = original


def test_semantic_cache_reuses_model():
    """模型 / 向量矩阵进程级复用：重建容器不重复 encode，close 不影响新容器。"""
    import types

    from matchers import vector_matcher as vm

    encode_calls = []
    fake_torch = types.ModuleType("torch")

    class _Tensor:
        pass

    fake_torch.Tensor = _Tensor
    fake_torch.float32 = "float32"
    fake_torch.tensor = lambda v, dtype=None: ("T", v)
    fake_torch.stack = lambda vs: ("MATRIX", tuple(vs))
    fake_st = types.ModuleType("sentence_transformers")

    class _Model:
        def __init__(self, *args, **kwargs):
            pass

        def encode(self, names, **kwargs):
            encode_calls.append(len(names))
            return [float(i) for i in range(len(names))]

    fake_st.SentenceTransformer = _Model
    fake_util = types.ModuleType("sentence_transformers.util")
    fake_util.cos_sim = lambda *a, **kw: None
    fake_st.util = fake_util

    keys = ("torch", "sentence_transformers", "sentence_transformers.util")
    saved = {k: sys.modules.get(k) for k in keys}
    sys.modules.update({"torch": fake_torch, "sentence_transformers": fake_st,
                        "sentence_transformers.util": fake_util})
    try:
        with tempfile.TemporaryDirectory() as d:
            model_dir = Path(d) / "model"
            model_dir.mkdir()
            cfg = {"VECTOR_ENABLED": True, "VECTOR_MODEL_PATH": model_dir,
                   "VECTOR_SIMILARITY_THRESHOLD": 0.7, "FUZZY_SCORE_THRESHOLD": 40}
            records = [{"ID": "a", "NAME": "套餐"}, {"ID": "b", "NAME": "宽带"}]
            v1 = vm.VectorMatcher(records, config=cfg, top_k=10)
            assert v1.semantic_available
            v2 = vm.VectorMatcher(records, config=cfg, top_k=10)
            assert v2.semantic_available
            eq(len(encode_calls), 1, "重建容器不应重复 encode 全量 NAME")
            assert v1.all_vectors_matrix is v2.all_vectors_matrix
            v1.close()
            assert not v1.semantic_available
            assert v2.semantic_available and v2.all_vectors_matrix is not None
    finally:
        for k, val in saved.items():
            if val is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = val


def test_call_stat_failed_flush_buffer_bounded():
    """统计旁路落库持续失败时缓冲有界，不随请求量无界堆积。"""
    from call_stat.counter import CallCounter, _MAX_BUFFERED_INCREMENTS

    with tempfile.TemporaryDirectory() as d:
        c = CallCounter({"DB_PATH": Path(d) / "call_sum.db",
                         "FLUSH_THRESHOLD": 10 ** 9})

        def boom(*args, **kwargs):
            raise RuntimeError("disk down")

        c.storage.apply_delta = boom
        for _ in range(_MAX_BUFFERED_INCREMENTS + 500):
            c.record_http()
        c.safe_flush()   # 异常由 safe_flush 收敛，不外溢
        eq(sum(c._total.values()) + sum(c._business.values()),
           _MAX_BUFFERED_INCREMENTS, "失败回放必须压回缓冲上界")


def test_semantic_cache_bounded():
    """名称库连续变更时语义缓存有界：最旧一套被挤出，内存不随重灌次数增长。"""
    import types

    from matchers import vector_matcher as vm

    fake_torch = types.ModuleType("torch")

    class _Tensor:
        pass

    fake_torch.Tensor = _Tensor
    fake_torch.float32 = "float32"
    fake_torch.tensor = lambda v, dtype=None: ("T", v)
    fake_torch.stack = lambda vs: ("MATRIX", tuple(vs))
    fake_st = types.ModuleType("sentence_transformers")

    class _Model:
        def __init__(self, *args, **kwargs):
            pass

        def encode(self, names, **kwargs):
            return [float(i) for i in range(len(names))]

    fake_st.SentenceTransformer = _Model
    fake_util = types.ModuleType("sentence_transformers.util")
    fake_util.cos_sim = lambda *a, **kw: None
    fake_st.util = fake_util

    keys = ("torch", "sentence_transformers", "sentence_transformers.util")
    saved = {k: sys.modules.get(k) for k in keys}
    saved_cache = vm._SEMANTIC_CACHE.copy()
    sys.modules.update({"torch": fake_torch, "sentence_transformers": fake_st,
                        "sentence_transformers.util": fake_util})
    vm._SEMANTIC_CACHE.clear()
    try:
        with tempfile.TemporaryDirectory() as d:
            model_dir = Path(d) / "model"
            model_dir.mkdir()
            cfg = {"VECTOR_ENABLED": True, "VECTOR_MODEL_PATH": model_dir,
                   "VECTOR_SIMILARITY_THRESHOLD": 0.7, "FUZZY_SCORE_THRESHOLD": 40}
            created = []
            for name in ("套餐", "宽带", "流量", "靓号"):
                v = vm.VectorMatcher([{"ID": "a", "NAME": name}], config=cfg, top_k=10)
                assert v.semantic_available
                created.append(v)
                eq(len(vm._SEMANTIC_CACHE),
                   min(len(created), vm._SEMANTIC_CACHE_MAX_ENTRIES),
                   "缓存条目数必须受上限约束")
            oldest_key = created[0]._cache_key(model_dir)
            assert oldest_key not in vm._SEMANTIC_CACHE, "最旧一套模型/矩阵应已被淘汰"
            latest_key = created[-1]._cache_key(model_dir)
            assert latest_key in vm._SEMANTIC_CACHE, "最新一套必须保留在缓存里"
            for v in created:
                v.close()
    finally:
        vm._SEMANTIC_CACHE.clear()
        vm._SEMANTIC_CACHE.update(saved_cache)
        for k, val in saved.items():
            if val is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = val
