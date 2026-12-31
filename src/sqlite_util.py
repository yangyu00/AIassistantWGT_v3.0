"""共享 SQLite 连接配置（纯标准库）。

正常部署环境固定 WAL + synchronous=NORMAL；某些容器/网络文件系统不支持
WAL 共享内存（PRAGMA 报 disk I/O error 或返回非 wal），此时回落 DELETE
并告警，保证写入侧与统计模块仍可运行。各包在入口函数内延迟导入本模块，
不破坏包根零第三方依赖。
"""
import sqlite3
import sys


def quote_identifier(identifier: str) -> str:
    """SQLite 标识符统一加引号（写入侧与在线只读侧共用一份实现）。"""
    return '"' + str(identifier).replace('"', '""') + '"'


def assert_same_batch(conn: sqlite3.Connection, meta_table: str, tables) -> None:
    """校验水位表里各业务表 batch 一致；缺记录 / 批次漂移抛 ValueError。

    写入侧 `verify_knowledge_db()` 与在线侧 `startup_check()` 共用的单一实现，
    避免两侧各自维护一份批次口径：一轮完整重灌后所有表必然同批次，不一致说明
    装配撞上切换事务中途状态或库被人为改过，必须拒绝 / 触发重灌。
    """
    rows = conn.execute(
        f"SELECT table_name, batch FROM {quote_identifier(meta_table)}").fetchall()
    meta = {row[0]: row[1] for row in rows}
    missing = [t for t in tables if t not in meta]
    if missing:
        raise ValueError(f"水位表缺 {missing} 记录，请重灌知识库")
    batches = {t: meta[t] for t in tables}
    if len(set(batches.values())) > 1:
        raise ValueError(f"知识库批次不一致 {batches}，请重跑 python -m knowledge")


def configure_connection(conn: sqlite3.Connection) -> str:
    """返回实际生效的 journal_mode（'wal' 或 'delete'）。"""
    try:
        mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] or "").lower()
    except sqlite3.OperationalError as exc:
        mode = ""
        print(f"[sqlite_util] 警告：WAL 不可用（{exc}），回落 journal_mode=DELETE",
              file=sys.stderr)
    if mode != "wal":
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.OperationalError as exc:
            # 某些网络/容器文件系统连 journal_mode PRAGMA 都拒绝；不因配置语句
            # 直接 fail-fast，沿用连接默认模式交给后续真实写入报错
            print(f"[sqlite_util] 警告：journal_mode=DELETE 回落失败（{exc}），沿用当前模式；"
                  "当前文件系统可能不支持 SQLite 写操作，请检查运行时卷的挂载点与文件系统，"
                  "后续真实写入将直接报错", file=sys.stderr)
        mode = "delete"
    try:
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.OperationalError as exc:
        print(f"[sqlite_util] 警告：synchronous=NORMAL 设置失败（{exc}），沿用当前设置",
              file=sys.stderr)
    return mode
