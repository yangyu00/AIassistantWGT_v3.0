"""写入侧独立进程入口：python -m knowledge [--check] [--db PATH] [--xlsx-dir DIR]

--db 缺省不再用写入侧自带的 DB_PATH，而是取 app_config.load_settings() 的装配结果，
与在线侧 services/reader.load_snapshot()、docker-entrypoint.sh 读同一个库。
"""
import argparse
import sys
from pathlib import Path

from app_config import load_settings
from knowledge.loader import (
    CONFLICT_WARN_THRESHOLD, XLSX_DIR, RegistryError, build_knowledge_db,
    find_article_keyword_conflicts, load_registry, verify_knowledge_db,
)


def report_conflicts(db_path: Path) -> None:
    """冲突关键字告警：只诊断不阻断，超过阈值才输出，避免噪音。"""
    conflicts = find_article_keyword_conflicts(db_path)
    if len(conflicts) > CONFLICT_WARN_THRESHOLD:
        detail = ", ".join(f"{kw!r} → {'/'.join(titles)}"
                           for kw, titles in conflicts.items())
        print(f"[knowledge] 警告：{len(conflicts)} 个重复关键字指向不同文章"
              f"（保留 xlsx 行序首条）：{detail}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="Excel 知识库 → SQLite 全量重灌")
    parser.add_argument(
        "--db", default=str(load_settings()["services"]["KNOWLEDGE_DB_PATH"]),
        help="目标 db 路径（默认取根 .env 装配结果，与在线侧同一个库）")
    parser.add_argument("--xlsx-dir", default=str(XLSX_DIR), help="xlsx 输入目录")
    parser.add_argument("--registry", default=None, help="registry.json 路径")
    parser.add_argument("--check", action="store_true", help="只做只读校验，不写库")
    args = parser.parse_args()

    try:
        registry = load_registry(Path(args.registry) if args.registry else None)
        if args.check:
            meta = verify_knowledge_db(Path(args.db), registry=registry,
                                       xlsx_dir=Path(args.xlsx_dir))
            for name, info in meta.items():
                print(f"{name}: rows={info['row_count']} batch={info['batch']} "
                      f"at={info['updated_at']} hash={info['source_hash'][:8]}")
            report_conflicts(Path(args.db))
            return 0
        result = build_knowledge_db(Path(args.db), Path(args.xlsx_dir), registry)
        for name, count in result.items():
            print(f"{name}: 灌入 {count} 行")
        report_conflicts(Path(args.db))
        print(f"知识库就绪：{args.db}")
        return 0
    except RegistryError as exc:
        print(f"配置损坏：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"重灌失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
