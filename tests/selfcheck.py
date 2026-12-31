"""离线自检聚合入口：反射收集 pytest 风格单元测试 + 两类静态检查。

用法：python tests/selfcheck.py   （退出码 0 表示全部通过）
单元测试在 tests/unit/test_*.py（装了 pytest 也可直接 pytest tests/unit）；
结构不变量与隔离子进程断言在 tests/static/check_structure.py；
需求锁定（本期明确不做 / 固定的东西）在 tests/static/check_requirements.py，
两者都可单独 python -m 运行。运行期临时产物全部落在 tempfile 目录。
"""
import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.unit.helpers import preflight_dependencies  # noqa: E402

STATIC_MODULES = ("tests.static.check_structure", "tests.static.check_requirements")


def discover_unit_modules():
    """自动发现 tests/unit 下的 test_*.py；新增单测无需再改聚合入口的模块清单。"""
    unit_dir = ROOT / "tests" / "unit"
    return tuple(f"tests.unit.{p.stem}" for p in sorted(unit_dir.glob("test_*.py")))


def gather():
    """返回 [(显示名, 可调用对象)]，按模块 → 函数名稳定排序。"""
    checks = []
    for mod_name in discover_unit_modules():
        mod = importlib.import_module(mod_name)
        short = mod_name.rsplit(".", 1)[-1]
        for attr in sorted(vars(mod)):
            obj = getattr(mod, attr)
            if attr.startswith("test_") and callable(obj):
                checks.append((f"{short}.{attr}", obj))
    for mod_name in STATIC_MODULES:
        static = importlib.import_module(mod_name)
        tag = "static" if mod_name.endswith("check_structure") else "requirements"
        for name, fn in static.collect_checks():
            checks.append((f"{tag}.{name}", fn))
    return checks


def main() -> int:
    rc = preflight_dependencies()
    if rc:
        return rc
    passed, failed = [], []
    checks = gather()
    for name, fn in checks:
        try:
            fn()
            passed.append(name)
            print(f"[PASS] {name}")
        except Exception as exc:
            failed.append((name, exc))
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
    print(f"\n自检结果：{len(passed)} 通过 / {len(failed)} 失败，共 {len(checks)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
