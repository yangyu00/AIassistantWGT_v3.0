"""在线业务层单元测试：八步编排、宣发索引语义、召回缓存与熔断。"""
import asyncio
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import services.assistant_service as assistant_service
from tests.unit.helpers import ROOT, eq, make_knowledge


def test_assistant_flow():
    from app_config import load_settings
    from matchers.rule_matcher import RuleMatcher
    from matchers.vector_matcher import VectorMatcher
    from services.assistant_service import AssistantService
    from services.reader import load_names, load_rules

    with tempfile.TemporaryDirectory() as d:
        db = make_knowledge(Path(d))
        cfg = load_settings()["services"]
        with ThreadPoolExecutor(max_workers=2) as ex:
            svc = AssistantService(
                class7_matcher=RuleMatcher(load_rules(db, "class7_rules")),
                class1_matcher=RuleMatcher(load_rules(db, "class1_rules")),
                vector_matcher=VectorMatcher(
                    load_names(db), config=load_settings()["matchers"],
                    top_k=cfg["FUZZY_TOP_K"]),
                config=cfg, executor=ex,
            )

            async def run():
                r1 = await svc.search("15020868271", None)
                eq((r1.key, r1.response.content.class_type, r1.response.content.answer),
                   ("ai_phone", 3, "15020868271"))
                r2 = await svc.search("15020868271 交400话费", None)
                eq((r2.key, r2.response.content.answer), ("ai_recharge", cfg["RECHARGE_SLOT_ID"]))
                eq(r2.response.content.other.money, "400")
                r3 = await svc.search("订购业务", None)
                eq(r3.key, "ai_class7")
                eq(r3.response.content.class_type, 7)
                r4 = await svc.search("完全无关的内容xyzxyz", None)
                assert r4.key in ("ai_fuzzy", "ai_fallback")
                return svc

            asyncio.run(run())
            svc.vector.close()


def test_article_keyword_conflicts():
    """重复关键字不得静默覆盖：保留首条、记入 conflicts 并告警。"""
    from services.article_service import ArticleService
    from services.reader import load_articles
    svc = ArticleService([
        {"图片地址": "i1", "关键字": "重复词", "跳转地址": "u1", "标题": "A"},
        {"图片地址": "i2", "关键字": "重复词", "跳转地址": "u2", "标题": "B"},
    ])
    eq(svc.index_map["重复词"]["title"], "A")
    eq(svc.conflicts, {"重复词": "B"})
    with tempfile.TemporaryDirectory() as d:
        real = ArticleService(load_articles(make_knowledge(Path(d))))
        assert real.conflicts, "随仓库 xlsx 的重复关键字未被记录"
        assert all(k in real.index_map for k in real.conflicts)


def test_article_index_equivalence():
    """首字符分桶索引必须与旧「按 index_map 插入序遍历、命中即返回」等价。"""
    from services.article_service import ArticleService
    from services.reader import load_articles
    with tempfile.TemporaryDirectory() as d:
        svc = ArticleService(load_articles(make_knowledge(Path(d))))

        def legacy(q):
            for kw in svc.index_map:
                if kw in q:
                    return kw
            return None

        assert len(svc._by_first_char) > 1, "未建立首字符分桶"
        questions = ["呼唤炮火", "云电脑相关", "完全不存在的关键词zzzz",
                     "套餐" * 3, "交400话费", "a" * 300,
                     "".join(list(svc.index_map)[:5]),
                     "我想了解" + next(iter(svc.index_map))]
        questions += list(svc.index_map)[:20]
        for q in questions:
            eq(svc._best_keyword(q), legacy(q), f"索引语义漂移: {q[:30]!r}")
        assert len(svc.index_map) == len(svc._order)


def test_adopt_protection_state():
    """热重载只承接熔断状态；旧知识库的召回缓存不得进入新容器。"""
    from matchers.rule_matcher import RuleMatcher
    from services.assistant_service import AssistantService

    class DummyVec:
        def fuzzy_match(self, question, top_k):
            return []

        def exact_match(self, text):
            return None

    def cfg(size):
        return {"RECHARGE_SLOT_ID": "x", "FUZZY_TOP_K": 10, "EXECUTOR_MAX_WORKERS": 4,
                "RECALL_CACHE_SIZE": size, "RECALL_BREAKER_FAILURES": 3,
                "RECALL_BREAKER_COOLDOWN_SEC": 5.0}

    with ThreadPoolExecutor(max_workers=2) as ex:
        def make(size):
            return AssistantService(class7_matcher=RuleMatcher([]),
                                    class1_matcher=RuleMatcher([]),
                                    vector_matcher=DummyVec(), config=cfg(size), executor=ex)
        old, new = make(2), make(1)
        old._cache_put(("q1", 10), ["a"])
        old._cache_put(("q2", 10), ["b"])
        old.breaker.on_failure()
        old.breaker.on_failure()
        new.adopt_protection_state(old)
        eq(len(new._cache), 0, "换库后召回缓存必须为空")
        eq(new._cache_get(("q2", 10)), None, "不得复用旧知识库的召回结果")
        eq(len(old._cache), 2, "旧容器缓存不应被改动")
        eq(new.breaker.state()["failures"], 2, "熔断失败计数应承接")
        eq(new.breaker.degraded(), 2, "降级计数应承接")


def test_recall_cache_and_breaker():
    """缓存命中不进线程池；连续超时熔断后快速失败，冷却后只放行一个探测。"""
    from matchers.rule_matcher import RuleMatcher
    from services.assistant_service import AssistantService, _CircuitBreaker

    class SlowVec:
        def __init__(self):
            self.calls, self.delay = 0, 0.0

        def fuzzy_match(self, question, top_k):
            self.calls += 1
            if self.delay:
                import time
                time.sleep(self.delay)
            return []

        def exact_match(self, text):
            return None

    v = SlowVec()
    cfg = {"RECHARGE_SLOT_ID": "x", "FUZZY_TOP_K": 10, "EXECUTOR_MAX_WORKERS": 4,
           "RECALL_CACHE_SIZE": 512, "RECALL_BREAKER_FAILURES": 2,
           "RECALL_BREAKER_COOLDOWN_SEC": 0.2}
    original_timeout = assistant_service._RECALL_TIMEOUT_SEC
    assistant_service._RECALL_TIMEOUT_SEC = 0.1   # 缩短用例时长，不改生产默认值
    try:
        with ThreadPoolExecutor(max_workers=2) as ex:
            svc = AssistantService(class7_matcher=RuleMatcher([]),
                                   class1_matcher=RuleMatcher([]),
                                   vector_matcher=v, config=cfg, executor=ex)

            async def run():
                await svc._recall_ids("同样的问题")
                await svc._recall_ids("同样的问题")
                eq(v.calls, 1, "第二次应命中缓存")
                v.delay = 0.5
                await svc._recall_ids("新超时问题1")
                await svc._recall_ids("新超时问题2")
                assert svc.breaker.state()["open"] is True, svc.breaker.state()
                before = v.calls
                eq(await svc._recall_ids("熔断期问题"), [])
                eq(v.calls, before, "熔断期不应再提交线程池")

            asyncio.run(run())

        cb = _CircuitBreaker(2, 0.15)
        cb.on_failure()
        cb.on_failure()
        assert cb.allow() is False
        import time
        time.sleep(0.2)
        assert cb.allow() is True and cb.allow() is False, "半开只放行一个探测"
        cb.on_success()
        assert cb.state()["open"] is False
    finally:
        assistant_service._RECALL_TIMEOUT_SEC = original_timeout
