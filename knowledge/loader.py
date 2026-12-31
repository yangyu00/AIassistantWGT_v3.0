"""写入侧：knowledge/xlsx/*.xlsx → knowledge/runtime/knowledge.db。

- 表声明来自 registry.json，配置损坏抛 RegistryError（入口退出码 2）；
- 每张表先灌 `<table>_stage`，再用显式 `BEGIN IMMEDIATE` 事务把上一套 RENAME 为
  `<table>_old`、stage RENAME 为当前套，并推进 `_knowledge_meta` 批次水位与源文件哈希；
  导入失败时当前套不动，整组 DDL 可回滚（Python sqlite3 的隐式事务不覆盖 DDL，
  必须手动 BEGIN/COMMIT/ROLLBACK，不能用 `with conn:` 代替）；
- `verify_knowledge_db()` 与在线侧 `services/reader.startup_check()` 同口径校验
  表齐备、列集合、水位行数；额外校验源文件哈希，使内容变更但行数不变也能被检出；
- 表名清单与列顺序的唯一声明是 `src/schema.py`；registry.json 只补充
  file / sheet / read_by 输入声明，`load_registry()` 强制校验两者一致；
  在线侧 services/reader.py 同样从 schema 生成期望值，唯一交集是磁盘上的 knowledge.db。
"""
import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from src.schema import EXPECTED_TABLES, META_TABLE, TABLE_COLUMNS
from src.sqlite_util import assert_same_batch, quote_identifier as _q
from src.text_patterns import KEYWORD_DELIMITER_PATTERN as _KEYWORD_DELIMITER

PACKAGE_DIR = Path(__file__).resolve().parent
REGISTRY_PATH = PACKAGE_DIR / "registry.json"
XLSX_DIR = PACKAGE_DIR / "xlsx"
# 仅 build_knowledge_db()/verify_knowledge_db() 的离线 API 兼容默认；
# 工具入口与在线侧一律显式传 db_path（见 knowledge/__main__.py、knowledge/sync.py），
# 真正生效的库路径唯一来源是 app_config.load_settings()["services"]["KNOWLEDGE_DB_PATH"]。
DB_PATH = PACKAGE_DIR / "runtime" / "knowledge.db"
CONFLICT_WARN_THRESHOLD = 0  # 冲突关键字超过该数即告警（0 = 任何冲突都告警），只告警不阻断重灌


class RegistryError(Exception):
    """registry.json 损坏或声明不合法。"""


def find_article_keyword_conflicts(db_path: Path = None) -> Dict[str, List[str]]:
    """只读扫描 articles 表的重复关键字（指向不同文章），供 --check / 灌库后告警。

    口径与 services/article_service.py 一致：关键字相同但「标题 / 跳转地址」不同才算真冲突，
    保留 xlsx 行序首条。只做诊断，不改数据、不影响 --check 的成败，避免历史数据里的
    存量冲突直接卡死服务启动。
    """
    db_path = Path(db_path) if db_path else DB_PATH
    if not db_path.is_file():
        return {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            f'SELECT {_q("关键字")}, {_q("标题")}, {_q("跳转地址")} FROM {_q("articles")}'
        ).fetchall()
    finally:
        conn.close()
    first: Dict[str, tuple] = {}
    conflicts: Dict[str, List[str]] = {}
    for kw_str, title, url in rows:
        text = str(kw_str or "")
        if text.lower() == "nan" or not text.strip():
            continue
        for kw in (k.strip() for k in _KEYWORD_DELIMITER.split(text)):
            if not kw:
                continue
            current = (str(title or ""), str(url or ""))
            if first.setdefault(kw, current) != current:
                conflicts.setdefault(kw, []).append(current[0])
    return conflicts


def load_registry(path: Path = None) -> dict:
    path = Path(path) if path else REGISTRY_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RegistryError(f"registry.json 读取/解析失败: {exc}") from exc
    tables = data.get("tables")
    if not isinstance(tables, list) or not tables:
        raise RegistryError("registry.json 缺少非空 tables 列表")
    declared = []
    for item in tables:
        if not isinstance(item, dict):
            raise RegistryError("tables 元素必须是对象")
        for key in ("name", "file", "sheet", "columns", "read_by"):
            if key not in item:
                raise RegistryError(f"表声明缺键 {key}: {item}")
        if item["read_by"] not in ("header", "position"):
            raise RegistryError(f"read_by 只能是 header/position: {item['name']}")
        cols = item["columns"]
        if not isinstance(cols, list) or not cols or len(set(cols)) != len(cols):
            raise RegistryError(f"columns 声明不合法: {item['name']}")
        name = str(item["name"])
        if not name.replace("_", "").isalnum():
            raise RegistryError(f"表名不合法: {name}")
        # 列集合/表名/顺序的唯一来源是 src/schema.py：registry 只补充输入声明，
        # 漂移在此直接失败，不再等在线侧 startup_check 或运行时 SELECT 才暴露。
        if name not in TABLE_COLUMNS:
            raise RegistryError(f"表 {name} 未在 src/schema.py 声明，禁止自定义表: {name}")
        if tuple(cols) != TABLE_COLUMNS[name]:
            raise RegistryError(
                f"表 {name} 列声明与 src/schema.py 不一致：registry={cols} "
                f"schema={list(TABLE_COLUMNS[name])}")
        declared.append(name)
    if tuple(declared) != EXPECTED_TABLES:
        raise RegistryError(
            f"表声明集合/顺序与 src/schema.py 不一致：registry={declared} "
            f"schema={list(EXPECTED_TABLES)}")
    return data


def _read_rows(table: dict, xlsx_dir: Path) -> List[List[str]]:
    """按 registry 声明读取 Sheet，返回字符串二维行（含表头由调用方决定）。"""
    from openpyxl import load_workbook  # 第三方库在入口函数内延迟加载

    path = xlsx_dir / table["file"]
    if not path.is_file():
        raise FileNotFoundError(f"知识库文件不存在: {path}")
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        if table["sheet"] not in wb.sheetnames:
            raise ValueError(f"{path.name} 缺 Sheet: {table['sheet']}")
        ws = wb[table["sheet"]]
        rows = []
        for raw in ws.iter_rows(values_only=True):
            rows.append(["" if v is None else str(v) for v in raw])
    finally:
        wb.close()

    cols = table["columns"]
    if table["read_by"] == "header":
        if not rows:
            raise ValueError(f"{path.name} 是空表")
        header = [str(v).strip() for v in rows[0]]
        missing = [c for c in cols if c not in header]
        if missing:
            raise ValueError(f"{path.name} 缺列: {missing}")
        idx = [header.index(c) for c in cols]
        body = rows[1:]
    else:
        idx = list(range(len(cols)))
        body = rows

    result = []
    for row in body:
        values = [(row[i].strip() if i < len(row) and row[i] is not None else "") for i in idx]
        if not any(values):
            continue
        result.append(values)
    return result


def _source_hash(table: dict, xlsx_dir: Path) -> str:
    """表声明 + xlsx 文件内容的 sha256：内容变更但行数不变时也能触发重灌。"""
    path = Path(xlsx_dir) / table["file"]
    digest = hashlib.sha256()
    digest.update(json.dumps(
        {"name": table["name"], "sheet": table["sheet"],
         "read_by": table["read_by"], "columns": table["columns"]},
        ensure_ascii=False, sort_keys=True).encode("utf-8"))
    digest.update(b"\0")
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _ensure_meta(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_q(META_TABLE)} ("
        "table_name TEXT PRIMARY KEY, batch INTEGER NOT NULL, row_count INTEGER NOT NULL, "
        "updated_at TEXT NOT NULL, source_hash TEXT NOT NULL DEFAULT '')"
    )
    # 老库没有 source_hash 列：在线侧按前 4 列读取，加列不破坏其契约
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({_q(META_TABLE)})")}
    if "source_hash" not in cols:
        conn.execute(
            f"ALTER TABLE {_q(META_TABLE)} ADD COLUMN source_hash TEXT NOT NULL DEFAULT ''")


def _next_batch(conn: sqlite3.Connection) -> int:
    """一轮重灌的全局批次号：所有业务表写同一个 batch。

    取现存最大 batch + 1，而不是各表各自 +1：只有全局批次才能让「四表同批次」
    成为写入侧真正保证的不变量，且某张表 batch 被人为改坏时，下一轮重灌能自愈。
    """
    row = conn.execute(f"SELECT MAX(batch) FROM {_q(META_TABLE)}").fetchone()
    return (int(row[0]) + 1) if row and row[0] is not None else 1


def _swap_one_table(conn: sqlite3.Connection, name: str, count: int,
                    source_hash: str, batch: int, now: str) -> None:
    """切换单张表并推进其水位；必须在显式事务内调用，便于整体回滚。"""
    old, stage = f"{name}_old", f"{name}_stage"
    conn.execute(f"DROP TABLE IF EXISTS {_q(old)}")
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    if exists:
        conn.execute(f"ALTER TABLE {_q(name)} RENAME TO {_q(old)}")
    conn.execute(f"ALTER TABLE {_q(stage)} RENAME TO {_q(name)}")
    conn.execute(
        f"INSERT INTO {_q(META_TABLE)} "
        "(table_name, batch, row_count, updated_at, source_hash) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(table_name) DO UPDATE SET "
        "batch=excluded.batch, row_count=excluded.row_count, "
        "updated_at=excluded.updated_at, source_hash=excluded.source_hash",
        (name, batch, count, now, source_hash),
    )


def build_knowledge_db(db_path: Path = None, xlsx_dir: Path = None, registry: dict = None) -> dict:
    """全量重灌；返回 {表名: 行数}。失败时当前套不动。"""
    db_path = Path(db_path) if db_path else DB_PATH
    xlsx_dir = Path(xlsx_dir) if xlsx_dir else XLSX_DIR
    registry = registry or load_registry()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    from src.sqlite_util import configure_connection  # 入口函数内延迟加载

    # autocommit：DDL 只在显式 BEGIN IMMEDIATE 内才属于同一事务
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    configure_connection(conn)
    prepared = []
    try:
        _ensure_meta(conn)
        # 1) 逐表灌 stage，每张表各自一个事务（失败只留 stage，不动当前套）
        for table in registry["tables"]:
            name, cols = table["name"], table["columns"]
            rows = _read_rows(table, xlsx_dir)
            source_hash = _source_hash(table, xlsx_dir)
            stage = f"{name}_stage"
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(f"DROP TABLE IF EXISTS {_q(stage)}")
                col_defs = ", ".join(f"{_q(c)} TEXT" for c in cols)
                conn.execute(f"CREATE TABLE {_q(stage)} ({col_defs})")
                placeholders = ", ".join("?" for _ in cols)
                conn.executemany(
                    f"INSERT INTO {_q(stage)} VALUES ({placeholders})", rows
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            prepared.append((name, len(rows), source_hash))

        # 2) 原子切换 + 水位推进：所有表的 RENAME 与 meta 写入在同一事务
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("BEGIN IMMEDIATE")
        try:
            batch = _next_batch(conn)   # 事务内先算一次，循环里所有表共用
            for name, count, source_hash in prepared:
                _swap_one_table(conn, name, count, source_hash, batch, now)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        # 上一套保留为 <table>_old，供人工对比/回滚；下一轮重灌时覆盖
        return {name: count for name, count, _ in prepared}
    except Exception:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        for name, _, _ in prepared:
            try:
                conn.execute(f"DROP TABLE IF EXISTS {_q(name + '_stage')}")
            except Exception:
                pass
        raise
    finally:
        conn.close()


def verify_knowledge_db(db_path: Path = None, registry: dict = None,
                        xlsx_dir: Path = None) -> Dict[str, dict]:
    """只读校验：返回 {表名: {batch, row_count, updated_at, source_hash}}；异常即需重灌。

    与在线侧 services/reader.startup_check() 同口径校验列集合、四表同批次与水位行数；
    另外比对源文件哈希，使「Excel 内容变了但行数没变」也能被 --check / 自动同步检出。
    """
    db_path = Path(db_path) if db_path else DB_PATH
    registry = registry or load_registry()
    xlsx_dir = Path(xlsx_dir) if xlsx_dir else XLSX_DIR
    if not db_path.is_file():
        raise ValueError(f"知识库不存在，请先运行 python -m knowledge: {db_path}")
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if META_TABLE not in present:
            raise ValueError(f"知识库缺水位表 {META_TABLE}，请先运行 python -m knowledge")
        meta = {}
        for row in conn.execute(
                f"SELECT table_name, batch, row_count, updated_at, source_hash FROM {_q(META_TABLE)}"):
            meta[row[0]] = {"batch": row[1], "row_count": row[2],
                            "updated_at": row[3], "source_hash": row[4] or ""}
        # 与在线侧 startup_check() 同口径：四表同批次才算一次完整重灌
        assert_same_batch(conn, META_TABLE, [t["name"] for t in registry["tables"]])
        for table in registry["tables"]:
            name, cols = table["name"], table["columns"]
            if name not in meta:
                raise ValueError(f"知识库缺表 {name}，请先运行 python -m knowledge")
            present_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({_q(name)})")}
            missing_cols = [c for c in cols if c not in present_cols]
            extra_cols = sorted(present_cols - set(cols))
            if missing_cols or extra_cols:
                raise ValueError(
                    f"表 {name} 列声明与写入侧不一致，缺列 {missing_cols} 多列 {extra_cols}；"
                    "请核对 src/schema.py 与 knowledge/registry.json 并重灌知识库")
            actual = conn.execute(f"SELECT COUNT(*) FROM {_q(name)}").fetchone()[0]
            if actual != meta[name]["row_count"]:
                raise ValueError(f"表 {name} 水位不一致：meta={meta[name]['row_count']} 实际={actual}")
            expected = _source_hash(table, xlsx_dir)
            if meta[name]["source_hash"] != expected:
                raise ValueError(
                    f"表 {name} 源文件已变更或缺少哈希（{table['file']}），请重跑 python -m knowledge")
        return meta
    finally:
        conn.close()
