"""知识库写入侧 / 在线只读侧单元测试：水位、列漂移、原子切换、源文件哈希。"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.unit.helpers import ROOT, eq, make_knowledge


def test_knowledge_and_reader():
    from services.reader import load_articles, load_names, load_rules, startup_check
    from services.article_service import ArticleService, parse_article_id
    from tests.unit.helpers import xlsx_rows
    with tempfile.TemporaryDirectory() as d:
        db = make_knowledge(Path(d))
        meta = startup_check(db)
        eq(len(meta), 4)
        eq(len(load_articles(db)), xlsx_rows("articles"))
        eq(len(load_names(db)), xlsx_rows("names"))
        eq(len(load_rules(db, "class7_rules")), xlsx_rows("class7_rules"))
        eq(parse_article_id("https://x/y#/message/detail?id=793562089482821632"),
           "793562089482821632")
        svc = ArticleService(load_articles(db))
        assert len(svc) >= 30
        hit = svc.search("云电脑相关", "13800138000") if "云电脑" in svc.index_map else None
        if hit is None:
            kw = next(iter(svc.index_map))
            hit = svc.search(f"我想了解{kw}", "13800138000")
        eq(hit.key, "article_hit")
        assert '"imagelink"' in hit.response.content.other
        assert '"phoneNumber": "13800138000"' in hit.response.content.other
        eq(hit.response.content.class_type, 2)
        miss = svc.search("完全不存在的关键词zzzz")
        eq(miss.key, "article_fallback")
        eq(miss.response.msg, "很抱歉，暂未查询到相关文章")


def test_reader_column_drift():
    """两侧列声明漂移时 startup_check 必须 fail-fast，而不是运行时错配。"""
    from services.reader import startup_check
    with tempfile.TemporaryDirectory() as d:
        db = make_knowledge(Path(d))
        conn = sqlite3.connect(db)
        try:
            conn.execute('ALTER TABLE "articles" DROP COLUMN "标题"')
            conn.commit()
        finally:
            conn.close()
        try:
            startup_check(db)
            raise AssertionError("列漂移未被检出")
        except ValueError as exc:
            assert "列声明与写入侧不一致" in str(exc)


def test_knowledge_atomic_swap():
    """切换事务中途失败：当前套、水位、_old / _stage 全部保持原状。"""
    from knowledge import loader
    from knowledge.loader import build_knowledge_db, verify_knowledge_db
    from services.reader import startup_check
    with tempfile.TemporaryDirectory() as d:
        db, xlsx = Path(d) / "knowledge.db", ROOT / "knowledge" / "xlsx"
        build_knowledge_db(db, xlsx)
        before = verify_knowledge_db(db, xlsx_dir=xlsx)
        orig, calls = loader._swap_one_table, [0]

        def injected(*a, **kw):
            calls[0] += 1
            if calls[0] == 2:            # 第 2 张表切换前注入失败
                raise OSError("injected swap failure")
            return orig(*a, **kw)

        loader._swap_one_table = injected
        try:
            build_knowledge_db(db, xlsx)
            raise AssertionError("注入失败未被抛出")
        except OSError as exc:
            assert "injected" in str(exc)
        finally:
            loader._swap_one_table = orig
        eq(verify_knowledge_db(db, xlsx_dir=xlsx), before)
        startup_check(db)               # 在线侧仍能按原水位启动
        conn = sqlite3.connect(str(db))
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
        finally:
            conn.close()
        assert not any(t.endswith("_old") for t in tables), tables
        assert not any(t.endswith("_stage") for t in tables), tables


def test_verify_column_drift():
    """写入侧 --check 与在线侧 startup_check 同口径；--registry 真的生效。"""
    from knowledge.loader import verify_knowledge_db
    from services.reader import startup_check
    with tempfile.TemporaryDirectory() as d:
        db, xlsx = make_knowledge(Path(d)), ROOT / "knowledge" / "xlsx"
        alt = Path(d) / "alt.json"
        reg = json.loads((ROOT / "knowledge/registry.json").read_text(encoding="utf-8"))
        reg["tables"].append({"name": "extra_table", "file": "articles.xlsx",
                              "sheet": "Sheet1", "read_by": "header", "columns": ["标题"]})
        alt.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
        base = subprocess.run([sys.executable, "-m", "knowledge", "--check",
                               "--db", str(db)], capture_output=True, text=True, cwd=str(ROOT))
        eq(base.returncode, 0, base.stderr)
        custom = subprocess.run([sys.executable, "-m", "knowledge", "--check",
                                 "--db", str(db), "--registry", str(alt)],
                                capture_output=True, text=True, cwd=str(ROOT))
        assert custom.returncode != 0 and "extra_table" in custom.stderr, \
            "--check 忽略了 --registry"

        conn = sqlite3.connect(db)
        try:
            conn.execute('ALTER TABLE "articles" DROP COLUMN "标题"')
            conn.commit()
        finally:
            conn.close()
        for fn in (lambda: startup_check(db),
                   lambda: verify_knowledge_db(db, xlsx_dir=xlsx)):
            try:
                fn()
                raise AssertionError("列漂移未 fail-fast")
            except ValueError as exc:
                assert "列声明与写入侧不一致" in str(exc)


def test_load_snapshot():
    """在线装配走单连接快照，五元组与独立加载同口径。"""
    from services.reader import load_articles, load_names, load_rules, load_snapshot
    from tests.unit.helpers import xlsx_rows
    with tempfile.TemporaryDirectory() as d:
        db = make_knowledge(Path(d))
        meta, articles, rules7, rules1, names = load_snapshot(db)
        eq(len(meta), 4)
        eq(len(articles), xlsx_rows("articles"))
        eq(len(rules7), xlsx_rows("class7_rules"))
        eq(len(rules1), xlsx_rows("class1_rules"))
        eq(len(names), xlsx_rows("names"))
        eq(articles, load_articles(db))
        eq(names, load_names(db))


def test_batch_drift_rejected():
    """四表批次不一致必须 fail-fast，不能装出跨批次混合索引。"""
    from services.reader import startup_check
    with tempfile.TemporaryDirectory() as d:
        db = make_knowledge(Path(d))
        conn = sqlite3.connect(db)
        try:
            conn.execute('UPDATE "_knowledge_meta" SET batch = 999 WHERE table_name = "names"')
            conn.commit()
        finally:
            conn.close()
        try:
            startup_check(db)
            raise AssertionError("批次漂移未被检出")
        except ValueError as exc:
            assert "批次不一致" in str(exc)


def test_source_hash_drift():
    """xlsx 内容变了但行数没变时，--check 必须检出并触发重灌。"""
    from openpyxl import load_workbook
    from knowledge.loader import build_knowledge_db, verify_knowledge_db
    with tempfile.TemporaryDirectory() as d:
        tmp, db = Path(d), Path(d) / "knowledge.db"
        xlsx = tmp / "xlsx"
        shutil.copytree(ROOT / "knowledge" / "xlsx", xlsx)
        build_knowledge_db(db, xlsx)
        assert verify_knowledge_db(db, xlsx_dir=xlsx)

        p = xlsx / "articles.xlsx"
        wb = load_workbook(p)
        wb["Sheet1"].cell(row=2, column=1).value = "https://example.com/changed.png"
        wb.save(p)
        wb.close()
        try:
            verify_knowledge_db(db, xlsx_dir=xlsx)
            raise AssertionError("源文件哈希漂移未检出")
        except ValueError as exc:
            assert "源文件已变更" in str(exc) or "缺少哈希" in str(exc)
        check = subprocess.run([sys.executable, "-m", "knowledge", "--check",
                                "--db", str(db), "--xlsx-dir", str(xlsx)],
                               capture_output=True, text=True, cwd=str(ROOT))
        assert check.returncode != 0, "--check 未检出源文件变更"
        build_knowledge_db(db, xlsx)
        assert verify_knowledge_db(db, xlsx_dir=xlsx)
