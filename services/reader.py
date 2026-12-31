"""在线侧只读知识库读取器。

与写入侧 knowledge/loader.py 互不引用，两侧唯一交集是磁盘上的 knowledge.db 文件；
表名清单、列顺序与水位表名统一取自 `src/schema.py`（写入侧 load_registry 会校验
registry.json 与它一致），不再各维护一份字面量。所有连接走 sqlite3 mode=ro。
startup_check 用 PRAGMA table_info 校验磁盘库与 schema 未漂移，并用
_knowledge_meta.batch 校验四表同批次，避免 SELECT 时报 OperationalError 或
dict(zip(...)) 静默错配。
在线装配统一走 load_snapshot()：单连接 + 只读事务，自检与四张表读取共享同一份快照。
"""
import sqlite3
from pathlib import Path
from typing import Dict, List, Sequence

from src.schema import EXPECTED_COLUMNS, EXPECTED_TABLES, META_TABLE, TABLE_COLUMNS
from src.sqlite_util import assert_same_batch, quote_identifier as _q

ARTICLE_COLUMNS = list(TABLE_COLUMNS["articles"])
RULE_COLUMNS = list(TABLE_COLUMNS["class7_rules"])
NAME_COLUMNS = list(TABLE_COLUMNS["names"])


def open_ro(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise ValueError(f"知识库不存在，请先运行 python -m knowledge: {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _startup_check_on(conn: sqlite3.Connection) -> Dict[str, dict]:
    """在给定连接上做启动自检，供单连接快照装配与独立自检共用。"""
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in EXPECTED_TABLES if t not in present]
    if missing:
        raise ValueError(f"知识库缺表 {missing}，请先运行 python -m knowledge")
    if META_TABLE not in present:
        raise ValueError(f"知识库缺水位表 {META_TABLE}，请先运行 python -m knowledge")
    meta = {}
    for row in conn.execute(
            f"SELECT table_name, batch, row_count, updated_at FROM {_q(META_TABLE)}"):
        meta[row[0]] = {"batch": row[1], "row_count": row[2], "updated_at": row[3]}
    # 写入侧按表各自推进 batch，一轮完整重灌后四张表必然同批次；不一致说明装配撞上了
    # 切换事务的中途状态，或库被人为改过，必须拒绝带病启动而不是装出跨批次索引。
    # 与写入侧 verify_knowledge_db() 共用同一份批次校验（见 src/sqlite_util.py）
    assert_same_batch(conn, META_TABLE, EXPECTED_TABLES)
    for name in EXPECTED_TABLES:
        present_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({_q(name)})")}
        missing_cols = [c for c in EXPECTED_COLUMNS[name] if c not in present_cols]
        extra_cols = sorted(present_cols - set(EXPECTED_COLUMNS[name]))
        if missing_cols or extra_cols:
            raise ValueError(
                f"表 {name} 列声明与写入侧不一致，缺列 {missing_cols} 多列 {extra_cols}；"
                "请核对 src/schema.py 与 knowledge/registry.json 并重灌知识库")
        actual = conn.execute(f"SELECT COUNT(*) FROM {_q(name)}").fetchone()[0]
        if actual != meta[name]["row_count"]:
            raise ValueError(f"表 {name} 水位不一致：meta={meta[name]['row_count']} 实际={actual}")
    return meta


def startup_check(db_path: Path) -> Dict[str, dict]:
    """启动自检独立入口：表齐备 + 批次一致 + 列集合 + 水位行数，失败直接 fail-fast。"""
    conn = open_ro(db_path)
    try:
        return _startup_check_on(conn)
    finally:
        conn.close()


def load_snapshot(db_path: Path):
    """在线装配唯一读库入口：单连接 + 只读事务快照，保证四张表同批次。

    startup_check 与四个 load_* 若各开一次 mode=ro 连接，装配期间发生重灌就可能装出
    跨批次的混合内存索引。这里在同一连接上 BEGIN 后完成自检与全部读取，事务内看到的
    是同一份库快照；返回 (meta, articles, class7_rules, class1_rules, names)。
    """
    conn = open_ro(db_path)
    try:
        conn.execute("BEGIN")
        try:
            snapshot = (
                _startup_check_on(conn),
                _select(conn, "articles", ARTICLE_COLUMNS),
                _select(conn, "class7_rules", RULE_COLUMNS),
                _select(conn, "class1_rules", RULE_COLUMNS),
                _select(conn, "names", NAME_COLUMNS),
            )
            conn.execute("COMMIT")
            return snapshot
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _select(conn: sqlite3.Connection, table: str, columns: Sequence[str]) -> List[dict]:
    cols = ", ".join(_q(c) for c in columns)
    cursor = conn.execute(f"SELECT {cols} FROM {_q(table)}")
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


# --- 自检 / 诊断入口（生产装配只走 load_snapshot，见 services/container.py）---
# 以下四个函数仅被 tests/unit 与离线排查消费，保留是为了可测性与磁盘表结构复核，
# 不参与在线请求路径；各开一条 mode=ro 连接，装配期不可用它们以免装出跨批次混合索引。

def load_articles(db_path: Path) -> List[dict]:
    conn = open_ro(db_path)
    try:
        return _select(conn, "articles", ARTICLE_COLUMNS)
    finally:
        conn.close()


def load_rules(db_path: Path, table: str) -> List[dict]:
    if table not in ("class7_rules", "class1_rules"):
        raise ValueError(f"未知规则表: {table}")
    conn = open_ro(db_path)
    try:
        return _select(conn, table, RULE_COLUMNS)
    finally:
        conn.close()


def load_names(db_path: Path) -> List[dict]:
    conn = open_ro(db_path)
    try:
        return _select(conn, "names", NAME_COLUMNS)
    finally:
        conn.close()
