"""知识库自动同步：只读检测 Excel 变更 → 全量重灌（原子切换）→ 由在线侧热重载索引。

设计要点：
- 检测口径复用写入侧 `verify_knowledge_db()`：表齐备 / 列集合 / 水位行数 /
  `_knowledge_meta.source_hash`（表声明 + xlsx 内容 sha256）。内容变了但行数不变、
  库缺失、库被改坏，都收敛到"需要重灌"这一个结论；
- 重灌复用 `build_knowledge_db()` 的双套表原子切换，不在本模块复制任何写入逻辑；
  重灌前用 `_assert_sources_ready()` 区分「库需重灌」与「xlsx 输入源缺失」，后者直接向上
  抛错由轮询下一轮重试，不退化成每轮重建 stage 表的失败循环；
- 本模块只做"检测 + 重灌"并返回是否发生变更，**不碰在线侧容器**，热重载由
  `main.py` 在拿到 True 后走与 `/api/admin/reload` 共用的重建路径；
- 全部同步阻塞工作由调用方放进线程池，本模块不起线程、不占事件循环；
- 轮询间隔的数值唯一来源是 src/timing.py（与旁路刷盘 / 清理间隔同惯例），
  不新增根 .env 键，保持 19 键键表与 `.env` / `.env.example` 的同步锁定不被打破；
- db_path 必须由调用方显式下发，不再回落写入侧自带的默认路径，避免与在线侧
  load_snapshot() 读到的库文件漂移。
"""
from pathlib import Path

from knowledge.loader import (
    XLSX_DIR, build_knowledge_db, find_article_keyword_conflicts,
    load_registry, verify_knowledge_db,
)
from src import timing as _TIMING
from src.log_util import safe_log

POLL_INTERVAL_SEC = _TIMING.POLL_INTERVAL_SEC  # 设为 <= 0 可关闭自动同步（仍保留启动同步）


def _assert_sources_ready(registry: dict, xlsx_dir: Path) -> None:
    """输入源缺失时直接抛错，不退化成「每轮校验失败 → 重灌失败 → 告警」的循环。

    校验失败的原因有两类：库需要重灌（正常路径），以及 xlsx 被改坏 / 临时移走
    （部署侧问题，重灌必然同样失败）。后者若混进前者，30s 轮询会不断重建 stage 表
    并污染日志，真正的原因反而被「重灌失败」掩盖。
    """
    missing = [t["file"] for t in registry["tables"]
               if not (xlsx_dir / t["file"]).is_file()]
    if missing:
        raise FileNotFoundError(f"知识库源文件缺失，等待部署侧补齐：{missing}")


def sync_if_changed(db_path: Path = None, xlsx_dir: Path = None,
                    registry: dict = None) -> bool:
    """校验知识库；有变更 / 缺失 / 损坏则全量重灌。返回本次是否发生重灌。

    db_path 必须由在线侧 `settings["services"]["KNOWLEDGE_DB_PATH"]` 显式传入，
    保证与 `services/reader.load_snapshot()` 读的是同一个文件；缺省直接报错，不再
    回落到写入侧自带的默认路径（那会让改了 KNOWLEDGE_DB_ROOT 的部署读到另一个库）。
    异常不外抛给调用方的业务响应，但会向上抛给轮询/启动流程，由其记录并重试/fail-fast。
    """
    if db_path is None:
        raise ValueError("知识库同步需显式传入 settings['services']['KNOWLEDGE_DB_PATH']")
    db_path = Path(db_path)
    xlsx_dir = Path(xlsx_dir) if xlsx_dir else XLSX_DIR
    registry = registry or load_registry()

    try:
        verify_knowledge_db(db_path, registry=registry, xlsx_dir=xlsx_dir)
        return False
    except Exception as exc:
        safe_log("info", f"[knowledge-sync] 知识库需重灌：{type(exc).__name__}: {exc}")

    _assert_sources_ready(registry, xlsx_dir)
    counts = build_knowledge_db(db_path, xlsx_dir, registry)
    safe_log("info", f"[knowledge-sync] 全量重灌完成：{counts}")
    conflicts = find_article_keyword_conflicts(db_path)
    if conflicts:
        detail = ", ".join(f"{kw!r} → {'/'.join(titles)}"
                           for kw, titles in conflicts.items())
        safe_log("warning", f"[knowledge-sync] {len(conflicts)} 个重复关键字指向不同文章"
                            f"（保留 xlsx 行序首条）：{detail}")
    return True
