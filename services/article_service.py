"""产品宣发服务：启动构建关键字索引，检索时命中即返回。

索引结构：首字符 → 该字符开头的关键字列表（按 xlsx 行序），并保存关键字的插入序。
检索时枚举问句每个位置，只与同位置首字符对应的候选关键字比对，取插入序最小的命中项，
与旧实现「按 index_map 插入序遍历、命中即返回」语义完全一致，但不再全表扫描。
"""
import json
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from services.response_builder import article_other_json, success_response
from services.routing import RouteHit, RouteKey
from src.log_util import safe_log
from src.text_patterns import KEYWORD_DELIMITER_PATTERN as _DELIMITER_PATTERN


def parse_article_id(jump_url: str) -> Optional[str]:
    """从标准 query 或 hash fragment 的 query 中解析 id 参数。"""
    parsed = urlparse(str(jump_url or ""))
    query_params = parse_qs(parsed.query)
    article_id = query_params.get("id", [None])[0]
    if not article_id and parsed.fragment and "?" in parsed.fragment:
        fragment_params = parse_qs(parsed.fragment.split("?", 1)[1])
        article_id = fragment_params.get("id", [None])[0]
    return article_id


class ArticleService:
    def __init__(self, articles: List[dict], *, phonenum_in_other: bool = True):
        self.index_map: Dict[str, dict] = {}
        # 重复且指向不同文章的关键字：不静默覆盖，记入 conflicts 供启动 summary / 日志暴露
        self.conflicts: Dict[str, str] = {}
        self.phonenum_in_other = phonenum_in_other
        self._order: Dict[str, int] = {}
        self._by_first_char: Dict[str, List[str]] = {}
        for row in articles:
            img_url = str(row.get("图片地址") or "")
            keyword_str = str(row.get("关键字") or "")
            jump_url = str(row.get("跳转地址") or "")
            title = str(row.get("标题") or "")
            if keyword_str.lower() == "nan" or not keyword_str.strip():
                continue
            article_data = {"answer": parse_article_id(jump_url),
                            "imagelink": img_url, "jumplink": jump_url, "title": title}
            for kw in (k.strip() for k in _DELIMITER_PATTERN.split(keyword_str)):
                if not kw:
                    continue
                kept = self.index_map.get(kw)
                if kept is None:
                    self.index_map[kw] = article_data
                    self._order[kw] = len(self._order)
                    self._by_first_char.setdefault(kw[0], []).append(kw)
                    continue
                if kept["title"] == article_data["title"] and kept["jumplink"] == article_data["jumplink"]:
                    continue
                # 确定性策略：保留 xlsx 行序中首条，命中即返回的顺序语义不变
                self.conflicts[kw] = article_data["title"]
                safe_log("warning", f"[article] 关键字 {kw!r} 重复且指向不同文章，"
                                    f"保留首条 {kept['title']!r}，忽略 {article_data['title']!r}")

    def __len__(self) -> int:
        return len(self.index_map)

    def _best_keyword(self, text: str) -> Optional[str]:
        """返回插入序最小的命中关键字；无命中返回 None。"""
        best_order, best_kw = None, None
        for pos, ch in enumerate(text):
            for kw in self._by_first_char.get(ch, ()):
                if text.startswith(kw, pos):
                    order = self._order[kw]
                    if best_order is None or order < best_order:
                        best_order, best_kw = order, kw
        return best_kw

    def search(self, question: str, phonenum: str = None) -> RouteHit:
        keyword = self._best_keyword(str(question or ""))
        if keyword is not None:
            article = self.index_map[keyword]
            phone = phonenum if self.phonenum_in_other and phonenum else None
            other = article_other_json(article["imagelink"], article["jumplink"],
                                      article["title"], phone)
            return RouteHit(
                RouteKey.ARTICLE_HIT,
                success_response(question, article["answer"] or "", "success", 2, other),
            )
        text = "很抱歉，暂未查询到相关文章"
        return RouteHit(
            RouteKey.ARTICLE_FALLBACK,
            success_response(question, text, "success", 2, None, msg=text),
        )
