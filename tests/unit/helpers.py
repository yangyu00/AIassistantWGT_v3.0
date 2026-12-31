"""自检公共工具：路径锚定、断言辅助、临时知识库构造与依赖前置探测。

单元测试模块（test_*.py）只依赖本模块；装了 pytest 后可直接 `pytest tests/unit`，
不装 pytest 时由 `python tests/selfcheck.py` 反射收集运行。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REQUIRED_DEPS = ("fastapi", "uvicorn", "pydantic", "loguru", "openpyxl",
                 "jieba", "rapidfuzz", "requests")


def eq(actual, expected, hint=""):
    assert actual == expected, f"{hint} 期望 {expected!r}，实际 {actual!r}"


def preflight_dependencies() -> int:
    """缺依赖时直接给出可执行的安装命令，而不是散落的 ModuleNotFoundError。"""
    import importlib.util
    missing = [m for m in REQUIRED_DEPS if importlib.util.find_spec(m) is None]
    if missing:
        print(f"缺少依赖 {', '.join(missing)}；"
              "请先执行 python -m pip install --extra-index-url "
              "https://download.pytorch.org/whl/cpu -r requirements.txt", file=sys.stderr)
        return 2
    return 0


def xlsx_rows(name: str) -> int:
    """按 registry 声明口径统计 xlsx 有效数据行，作为落库行数的动态期望值。"""
    import json
    from openpyxl import load_workbook
    reg = json.loads((ROOT / "knowledge/registry.json").read_text(encoding="utf-8"))
    table = next(t for t in reg["tables"] if t["name"] == name)
    wb = load_workbook(ROOT / "knowledge/xlsx" / table["file"],
                       read_only=True, data_only=True)
    try:
        rows = list(wb[table["sheet"]].iter_rows(values_only=True))
    finally:
        wb.close()
    body = rows[1:] if table["read_by"] == "header" else rows
    return sum(1 for r in body if any(v is not None and str(v).strip() for v in r))


def make_knowledge(tmp: Path):
    from knowledge.loader import build_knowledge_db
    result = build_knowledge_db(tmp / "knowledge.db", ROOT / "knowledge" / "xlsx")
    eq(result["articles"], xlsx_rows("articles"))
    eq(result["names"], xlsx_rows("names"))
    eq(result["class7_rules"], xlsx_rows("class7_rules"))
    eq(result["class1_rules"], xlsx_rows("class1_rules"))
    return tmp / "knowledge.db"
