"""知识库表结构的唯一声明（纯标准库、零 I/O）。

写入侧 `knowledge/registry.json` 只负责「文件 / Sheet / 读取方式」等输入声明，
在线侧 `services/reader.py` 只做只读消费；表名清单、列集合与水位表名在这里
单点声明，两侧都从本模块生成期望值，不再各维护一份字面量。

- `knowledge.loader.load_registry()` 校验 registry 的 name / columns / 顺序与本模块一致，
  声明漂移直接抛 `RegistryError`（手动入口退出码 2），不会等灌库后才发现；
- `services/reader._startup_check_on()` 用 `PRAGMA table_info` 校验磁盘库的实际列集合
  与本模块一致，漂移即 fail-fast。

因此改列声明只需改这里并同步 registry.json（校验会强制两边一致），
不需要再手工同步 services/reader.py 的常量。
"""
from typing import Dict, Tuple

META_TABLE = "_knowledge_meta"

TABLE_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "articles": ("图片地址", "关键字", "跳转地址", "标题"),
    "class7_rules": ("ID", "话术", "停止词"),
    "class1_rules": ("ID", "话术", "停止词"),
    "names": ("ID", "NAME"),
}

EXPECTED_TABLES: Tuple[str, ...] = tuple(TABLE_COLUMNS)
EXPECTED_COLUMNS: Dict[str, Tuple[str, ...]] = dict(TABLE_COLUMNS)
