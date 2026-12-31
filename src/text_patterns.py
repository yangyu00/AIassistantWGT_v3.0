"""跨写入侧与在线侧共用的文本模式（纯标准库、零 I/O）。

宣发关键字的分隔符必须两处同源：在线侧 `services/article_service.py` 用它建
首字符倒排索引，写入侧 `knowledge/loader.py` 用它扫描「重复关键字指向不同文章」
的诊断冲突。原实现两处各写一份完全相同的 re.compile 字面量，靠注释维系口径，
改一处就会让启动 summary 的冲突告警与线上索引语义分叉。
"""
import re

KEYWORD_DELIMITER_PATTERN = re.compile(r"[,\，、/\\;\s]+")
