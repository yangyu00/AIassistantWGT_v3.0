"""在线进程服务容器：显式装配替代原始实现的模块级全局变量。

lifespan startup 调 ServiceContainer.startup() 一次性装配；
shutdown 调 close() 关闭向量资源与线程池，不留悬挂资源。
"""
from concurrent.futures import ThreadPoolExecutor

from matchers.rule_matcher import RuleMatcher
from matchers.vector_matcher import VectorMatcher
from services.article_service import ArticleService
from services.assistant_service import AssistantService
from services.reader import load_snapshot


class ServiceContainer:
    def __init__(self, config: dict, meta: dict, article_service: ArticleService,
                 assistant_service: AssistantService, vector: VectorMatcher,
                 executor: ThreadPoolExecutor):
        self.config = config
        self.meta = meta
        self.article = article_service
        self.assistant = assistant_service
        self.vector = vector
        self.executor = executor

    @classmethod
    def startup(cls, config: dict, matcher_config: dict) -> "ServiceContainer":
        db_path = config["KNOWLEDGE_DB_PATH"]
        # 单连接只读事务快照：缺库/缺表/批次不一致/水位不一致 → fail-fast，
        # 且四张表必然来自同一批次，不会与并发重灌装出混合索引。
        meta, articles, rules7, rules1, names = load_snapshot(db_path)

        executor = None
        vector = None
        try:
            use_cleaned = config["RULE_MATCH_CLEANED_TEXT"]
            class7 = RuleMatcher(rules7, use_cleaned_text=use_cleaned)
            class1 = RuleMatcher(rules1, use_cleaned_text=use_cleaned)
            vector = VectorMatcher(names, config=matcher_config, top_k=config["FUZZY_TOP_K"])
            executor = ThreadPoolExecutor(max_workers=config["EXECUTOR_MAX_WORKERS"])
            article_service = ArticleService(
                articles, phonenum_in_other=config["ARTICLE_PHONENUM_IN_OTHER"])
            assistant_service = AssistantService(
                class7_matcher=class7, class1_matcher=class1, vector_matcher=vector,
                config=config, executor=executor)
            return cls(config, meta, article_service, assistant_service, vector, executor)
        except Exception:
            if vector is not None:
                vector.close()
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
            raise

    def summary(self) -> dict:
        return {
            "knowledge_tables": {k: v["row_count"] for k, v in self.meta.items()},
            "article_keywords": len(self.article),
            "article_keyword_conflicts": len(self.article.conflicts),
            "class7_rules": len(self.assistant.class7),
            "class1_rules": len(self.assistant.class1),
            "names": len(self.vector),
            "semantic_available": self.vector.semantic_available,
            "executor_workers": self.config["EXECUTOR_MAX_WORKERS"],
            "recall_slots": self.assistant.recall_limit,
            "recall_cache_size": self.assistant.cache_size,
            "recall_breaker": self.assistant.breaker.state(),
            "recall_degraded_requests": self.assistant.breaker.degraded(),
            "recall_inflight": self.assistant.inflight(),
        }

    def close(self) -> None:
        # 调用方一律在线程池里执行（lifespan shutdown / 旧容器延迟释放）。
        # 必须先等在途召回收敛再释放向量资源：顺序颠倒会静默摘掉语义召回那一路，
        # 异常被 _semantic_hit_indices 吞掉后只留一条 warning，返回不完整结果。
        self.executor.shutdown(wait=True, cancel_futures=False)
        self.vector.close()
