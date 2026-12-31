"""规则匹配器：括号组 AND、括号外 OR、组间 OR、停止词短路。

- 条件与停止词在构造时一次性预编译；
- 判定默认使用清洗后的文本；use_cleaned_text=False 时关键词与停止词都作用在原文上；
- 只依赖标准库，构造入参为已加载的规则字典列表，I/O 由 services/reader.py 负责。
"""
import re
from dataclasses import dataclass, field
from typing import List, Literal, Optional, TypedDict

from matchers.text_clean import clean_and_transform_text


class KeywordGroup(TypedDict):
    type: Literal["or", "and"]
    keywords: List[str]


@dataclass
class CompiledRule:
    rule_id: str
    groups: List[KeywordGroup] = field(default_factory=list)
    stop_words: List[str] = field(default_factory=list)


_AND_PATTERN = re.compile(r"[\(（](.*?)[\)）]")
_SPLIT_PATTERN = re.compile(r"[、,，]")


def parse_condition(condition_str: str) -> List[KeywordGroup]:
    """解析单元格逻辑串为若干 OR 关系的关键词组。"""
    if not condition_str:
        return []
    groups: List[KeywordGroup] = []
    for match in _AND_PATTERN.findall(condition_str):
        keywords = [clean_and_transform_text(k.strip()) for k in _SPLIT_PATTERN.split(match)]
        keywords = [k for k in keywords if k]
        if keywords:
            groups.append({"type": "and", "keywords": keywords})
    or_part = _AND_PATTERN.sub(" ", condition_str)
    or_keywords = [clean_and_transform_text(k.strip()) for k in _SPLIT_PATTERN.split(or_part)]
    or_keywords = [k for k in or_keywords if k]
    if or_keywords:
        groups.append({"type": "or", "keywords": or_keywords})
    return groups


def parse_stop_words(stop_words_str: str) -> List[str]:
    if not stop_words_str:
        return []
    words = set()
    for word in _SPLIT_PATTERN.split(str(stop_words_str)):
        cleaned = clean_and_transform_text(word.strip())
        if cleaned:
            words.add(cleaned)
    return sorted(words)


class RuleMatcher:
    def __init__(self, rules: List[dict], *, use_cleaned_text: bool = True):
        self.use_cleaned_text = use_cleaned_text
        self.rules: List[CompiledRule] = []
        for row in rules:
            condition = row.get("话术", "") or ""
            if not str(condition).strip():
                continue
            self.rules.append(CompiledRule(
                rule_id=str(row.get("ID") or ""),
                groups=parse_condition(str(condition)),
                stop_words=parse_stop_words(row.get("停止词", "") or ""),
            ))

    def __len__(self) -> int:
        return len(self.rules)

    def match(self, text: str) -> Optional[str]:
        if not text:
            return None
        processed = clean_and_transform_text(text)
        haystack = processed if self.use_cleaned_text else text
        for rule in self.rules:
            # 停止词与关键词都作用在 haystack 上，use_cleaned_text=False 才是完整回退
            if any(sw in haystack for sw in rule.stop_words):
                continue
            for group in rule.groups:
                if not group["keywords"]:
                    continue
                if group["type"] == "and" and all(kw in haystack for kw in group["keywords"]):
                    return rule.rule_id
                if group["type"] == "or" and any(kw in haystack for kw in group["keywords"]):
                    return rule.rule_id
        return None
