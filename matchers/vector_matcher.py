"""精确匹配 + 多路召回 + 重排序（名称库 class1or4）。

模块要点：
- sentence-transformers / torch / jieba / rapidfuzz 全部在入口函数内延迟导入；
  包根与 import 期零重依赖，模型或依赖缺失只告警并降级，不让服务启动失败；
- 配置由 ServiceContainer 注入（源自根 .env 的唯一装配），算法层不反向依赖配置装配；
- 语义模型与向量矩阵进程级复用（有界 LRU，上限 2）：热重载重建 ServiceContainer
  时，只要模型目录与名称库内容未变就命中缓存，不重复加载模型、不重复 encode
  全量 NAME，也不会在旧容器 5s 释放窗口内出现第二份模型 / 向量矩阵；名称库
  内容变化时新 key 挤掉最旧一套，缓存总体积不随变更次数增长；
- 模糊召回显式 limit=None 按阈值召回全部候选，不再被默认 top5 截断；
- 重依赖不可用时退化为「规则 + 精确 + 字符串模糊 + 字符序列重排」召回。
"""
import hashlib
import threading
from collections import OrderedDict
from difflib import SequenceMatcher
from typing import Dict, List, Optional

from matchers.text_clean import clean_and_transform_text
from src.log_util import safe_log as _log

# 进程级有界 LRU 缓存：key = (模型目录, 名称库内容摘要) → (model, matrix, torch, cos_sim, 有效下标)
# 上限 2 = 当前容器 + 上一套，覆盖旧容器 5s 释放窗口内仍可能命中的场景；
# 名称库内容变化会生成新 key，最旧一套由 _cache_put() 淘汰并交回 GC，避免
# 「30s 轮询 + 自动热重载 + 每次都 encode 全量 NAME」组合下模型/矩阵常驻内存单调增长。
# 这是模块级常量、不进入 19 键键表；VectorMatcher.close() 只解除实例引用，不动缓存。
_SEMANTIC_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_SEMANTIC_CACHE_LOCK = threading.Lock()
_SEMANTIC_CACHE_MAX_ENTRIES = 2


def _cache_put(key: tuple, value: tuple) -> None:
    """写入并挤出最旧条目；被淘汰的局部引用随即释放，张量内存由引用计数/GC 回收。"""
    evicted = []
    with _SEMANTIC_CACHE_LOCK:
        _SEMANTIC_CACHE[key] = value
        _SEMANTIC_CACHE.move_to_end(key)
        while len(_SEMANTIC_CACHE) > _SEMANTIC_CACHE_MAX_ENTRIES:
            evicted.append(_SEMANTIC_CACHE.popitem(last=False))
    del evicted


class VectorMatcher:
    def __init__(self, records: List[Dict], config: dict, top_k: int):
        # config / top_k 均由 ServiceContainer 注入（唯一装配 settings['matchers'] 与
        # settings['services']['FUZZY_TOP_K']），算法层不维护第二份默认值。
        self.config = config
        self.top_k = top_k
        self.records = [
            {"ID": str(row.get("ID") or ""),
             "NAME": clean_and_transform_text(str(row.get("NAME") or ""))}
            for row in records
        ]
        self.all_names = [r["NAME"] for r in self.records]
        # NAME -> 第一个匹配的 ID（与旧逻辑「按 records 顺序取首个」一致），避免按名全表扫描
        self._name_to_id: Dict[str, str] = {}
        for record in self.records:
            self._name_to_id.setdefault(record["NAME"], record["ID"])

        self.semantic_model = None
        self.all_vectors_matrix = None
        self.valid_indices: List[int] = []
        self._torch = None
        self._cos_sim = None
        self._fuzzy_degraded_logged = False
        self.semantic_available = False
        if self.config["VECTOR_ENABLED"]:
            self._init_semantic()

    def __len__(self) -> int:
        return len(self.records)

    def _cache_key(self, model_path) -> tuple:
        digest = hashlib.sha256("\0".join(self.all_names).encode("utf-8")).hexdigest()
        return (str(model_path), digest)

    def _init_semantic(self) -> None:
        try:
            import torch
            from sentence_transformers import SentenceTransformer
            from sentence_transformers.util import cos_sim
        except Exception as exc:
            _log("warning", f"语义依赖不可用（{type(exc).__name__}），降级为非语义召回")
            return
        model_path = self.config["VECTOR_MODEL_PATH"]
        if not model_path.is_dir():
            _log("warning", f"语义模型目录不存在：{model_path}，降级为非语义召回")
            return
        key = self._cache_key(model_path)
        with _SEMANTIC_CACHE_LOCK:
            cached = _SEMANTIC_CACHE.get(key)
            if cached is not None:
                _SEMANTIC_CACHE.move_to_end(key)
        if cached is not None:
            model, matrix, torch_mod, cos_sim_fn, indices = cached
            self.semantic_model, self.all_vectors_matrix = model, matrix
            self._torch, self._cos_sim = torch_mod, cos_sim_fn
            self.valid_indices = list(indices)
            self.semantic_available = True
            _log("info", f"语义模型命中进程级缓存，复用 {len(indices)} 条向量：{model_path}")
            return
        try:
            model = SentenceTransformer(str(model_path), device="cpu",
                                        tokenizer_kwargs={"fix_mistral_regex": True})
            embeddings = model.encode(self.all_names, show_progress_bar=False)
            vectors = []
            for idx, vec in enumerate(embeddings):
                tensor = vec if isinstance(vec, torch.Tensor) else torch.tensor(vec, dtype=torch.float32)
                vectors.append(tensor)
                self.valid_indices.append(idx)
            matrix = torch.stack(vectors) if vectors else None
            if matrix is None:
                _log("warning", "名称库向量为空，降级为非语义召回")
                self.valid_indices = []
                return
            _cache_put(key, (model, matrix, torch, cos_sim,
                             tuple(self.valid_indices)))
            self._torch, self._cos_sim = torch, cos_sim
            self.semantic_model, self.all_vectors_matrix = model, matrix
            self.semantic_available = True
            _log("info", f"语义模型载入完毕：{model_path}，向量数={len(vectors)}")
        except Exception as exc:
            self.valid_indices = []
            _log("warning", f"语义模型载入失败（{type(exc).__name__}: {exc}），降级为非语义召回")

    def exact_match(self, text: str) -> Optional[str]:
        """清洗后的问题作为名称子串比对，恰好唯一命中才返回 ID。"""
        processed = clean_and_transform_text(text or "")
        if not processed:
            return None
        matched = [r["ID"] for r in self.records if processed in r["NAME"]]
        return matched[0] if len(matched) == 1 else None

    def _words(self, question: str) -> List[str]:
        try:
            import jieba
            return [w for w in jieba.lcut(question) if w.strip()]
        except Exception:
            cleaned = clean_and_transform_text(question)
            grams = {cleaned} if cleaned else set()
            grams.update(cleaned[i:i + 2] for i in range(len(cleaned) - 1))
            return [g for g in grams if g]

    def _fuzzy_names(self, question: str) -> List[str]:
        """按阈值召回全部相似名称：limit=None 才不会像旧实现那样被默认 top5 截断。"""
        threshold = self.config["FUZZY_SCORE_THRESHOLD"]
        try:
            from rapidfuzz import fuzz, process
            # WRatio 与旧 fuzzywuzzy.process.extract 默认 scorer 同口径，C 实现更快
            return [choice for choice, score, _ in process.extract(
                question, self.all_names, scorer=fuzz.WRatio,
                score_cutoff=threshold, limit=None)]
        except Exception as exc:
            if not self._fuzzy_degraded_logged:
                self._fuzzy_degraded_logged = True
                _log("warning", f"rapidfuzz 不可用（{type(exc).__name__}: {exc}），"
                                "模糊召回降级为 SequenceMatcher 纯 Python 全表比对，性能明显下降")
            return [name for name in self.all_names
                    if SequenceMatcher(None, question, name).ratio() * 100 >= threshold]

    def _semantic_hit_indices(self, question: str) -> List[int]:
        if not self.semantic_available:
            return []
        try:
            q_embedding = self.semantic_model.encode(question, convert_to_tensor=True)
            scores = self._cos_sim(q_embedding, self.all_vectors_matrix)[0]
            hits = self._torch.where(scores >= self.config["VECTOR_SIMILARITY_THRESHOLD"])[0]
            return [self.valid_indices[int(idx)] for idx in hits]
        except Exception as exc:
            _log("warning", f"语义召回失败（{type(exc).__name__}），本次跳过该路召回")
            return []

    def fuzzy_match(self, question: str, top_k: int = None) -> List[str]:
        """三路召回 + SequenceMatcher 重排序，取前 top_k 个 ID。"""
        limit = top_k if top_k is not None else self.top_k
        candidates: Dict[str, dict] = {}

        words = self._words(question)
        if words:
            for record in self.records:
                if any(word in record["NAME"] for word in words):
                    candidates[record["ID"]] = record

        for name in self._fuzzy_names(question):
            rule_id = self._name_to_id.get(name)
            if rule_id is not None:
                candidates[rule_id] = {"ID": rule_id, "NAME": name}

        for idx in self._semantic_hit_indices(question):
            record = self.records[idx]
            candidates[record["ID"]] = record

        if not candidates:
            return []
        ranked = sorted(candidates.values(),
                        key=lambda r: SequenceMatcher(None, question, r["NAME"]).ratio(),
                        reverse=True)
        return [r["ID"] for r in ranked[:limit]]

    def close(self) -> None:
        """只解除实例引用；共享模型 / 矩阵留在有界 LRU 缓存供下一个容器复用。"""
        self.semantic_model = None
        self.all_vectors_matrix = None
        self._torch = None
        self._cos_sim = None
        self.semantic_available = False
