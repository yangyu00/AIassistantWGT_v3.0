"""知识库自动同步：无变更不写库、Excel 变更自动重灌、首次缺库自动灌库。"""
import shutil
import sqlite3
import tempfile
from pathlib import Path

from openpyxl import load_workbook
from tests.unit.helpers import ROOT, eq


def _xlsx_copy(tmp: Path) -> Path:
    xlsx = tmp / "xlsx"
    shutil.copytree(ROOT / "knowledge" / "xlsx", xlsx)
    return xlsx


def test_sync_no_change_is_readonly():
    """库与 Excel 一致时返回 False，不推进 batch、不写库。"""
    from knowledge.loader import verify_knowledge_db
    from knowledge.sync import sync_if_changed
    with tempfile.TemporaryDirectory() as d:
        tmp, db = Path(d), Path(d) / "custom.db"
        xlsx = _xlsx_copy(tmp)
        eq(sync_if_changed(db, xlsx), True, "缺库应自动灌库")
        before = verify_knowledge_db(db, xlsx_dir=xlsx)
        eq(sync_if_changed(db, xlsx), False, "无变更不应重灌")
        eq(verify_knowledge_db(db, xlsx_dir=xlsx), before, "batch 不应推进")


def test_sync_detects_excel_change():
    """内容变更但行数不变时自动重灌，且在线侧仍可按同批次快照装配。"""
    from knowledge.loader import verify_knowledge_db
    from knowledge.sync import sync_if_changed
    from services.reader import load_snapshot
    with tempfile.TemporaryDirectory() as d:
        tmp, db = Path(d), Path(d) / "custom.db"
        xlsx = _xlsx_copy(tmp)
        eq(sync_if_changed(db, xlsx), True)
        before = verify_knowledge_db(db, xlsx_dir=xlsx)["articles"]["batch"]

        p = xlsx / "articles.xlsx"
        wb = load_workbook(p)
        wb["Sheet1"].cell(row=2, column=1).value = "https://example.com/changed.png"
        wb.save(p)
        wb.close()

        eq(sync_if_changed(db, xlsx), True, "Excel 变更应触发重灌")
        after = verify_knowledge_db(db, xlsx_dir=xlsx)["articles"]["batch"]
        assert after > before, f"重灌后 batch 应推进：{before} -> {after}"
        meta, articles, rules7, rules1, names = load_snapshot(db)
        eq(len(meta), 4)
        eq(len(set(v["batch"] for v in meta.values())), 1, "四表必须同批次")
        assert articles and rules7 and rules1 and names
        eq(sync_if_changed(db, xlsx), False, "重灌后再次轮询不应重复重灌")


def test_sync_repairs_corrupted_meta():
    """水位/批次被改坏时，自动同步能自愈而不需人工介入。"""
    from knowledge.sync import sync_if_changed
    from services.reader import startup_check
    with tempfile.TemporaryDirectory() as d:
        tmp, db = Path(d), Path(d) / "custom.db"
        xlsx = _xlsx_copy(tmp)
        eq(sync_if_changed(db, xlsx), True)
        conn = sqlite3.connect(db)
        try:
            conn.execute('UPDATE "_knowledge_meta" SET batch = 999 WHERE table_name = "names"')
            conn.commit()
        finally:
            conn.close()
        eq(sync_if_changed(db, xlsx), True, "批次漂移应触发重灌自愈")
        eq(len(startup_check(db)), 4)


def test_sync_interval_config():
    """轮询间隔为模块常量且为正数，不新增根 .env 键。"""
    from app_config import DEFAULTS
    from knowledge.sync import POLL_INTERVAL_SEC
    assert POLL_INTERVAL_SEC > 0
    assert isinstance(POLL_INTERVAL_SEC, float)
    assert not any("POLL" in k for k in DEFAULTS), "轮询间隔不应进 .env 键表"
