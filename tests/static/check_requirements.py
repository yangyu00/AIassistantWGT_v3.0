"""需求锁定断言：与结构不变量分开，避免合法演进被结构自检误伤。

这里的检查表达的是「本期需求明确不做 / 明确固定的东西」，不是代码结构约束：
换 torch 版本、改文档措辞、重新引入 CI 等合法演进会在这里失败，应当连同本文件
一起评审修改；`tests/static/check_structure.py` 只保留可执行的结构与行为不变量。

可单独运行：python -m tests.static.check_requirements
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def check_no_daily_avl_export():
    """需求变更锁定：每日 01:00 独立进程导出 AVL 文件已整体移除。"""
    assert not (ROOT / "req_log/exporter.py").exists(), "仍存在导出侧 exporter.py"
    assert not (ROOT / "req_log/runtime/export").exists()
    scan = {
        "app_config.py", "main.py", "run.sh", "Dockerfile", ".env", ".env.example",
        "README.md", "how_to_run.txt", "req_log/README.md", "req_log/__main__.py",
        "req_log/collector.py", "req_log/__init__.py", "tests/selfcheck.py",
        "tests/README.md", "tests/unit/test_bypass.py", "tests/unit/test_config.py",
    }
    # 只保留导出侧专属标识符；01:00 / flock 这类泛词会误伤正常文案与后续重构。
    forbidden = ("WGT_FLUSH_URL", "--flush-url", "REQ_LOG_AVL_PREFIX",
                 "REQ_LOG_EXPORT_DIRNAME", "REQ_LOG_SKIP_EMPTY_EXPORT",
                 ".export.lock", "--export", "000000.AVL", "export_day",
                 "POST /api/req_log/flush", '"EXPORT_DIR"', "AVL_PREFIX")
    for rel in sorted(scan):
        content = (ROOT / rel).read_text(encoding="utf-8")
        for word in forbidden:
            assert word not in content, f"{rel} 仍残留导出侧痕迹：{word}"


def check_deploy_requirements():
    """部署侧需求锁定：不注入导出基址、不内置 CI、只锁 CPU 版 torch。"""
    run = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "WGT_FLUSH_URL" not in run, "仍注入导出侧 flush 基址"
    assert "--network container:$NAME" not in run, "仍为导出侧共享常驻容器网络"
    assert not (ROOT / ".github").exists(), "仓库不内置 CI 工作流"
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--extra-index-url https://download.pytorch.org/whl/cpu" in dockerfile, \
        "Dockerfile 未指向 PyTorch CPU 索引"
    locks = (ROOT / "constraints.txt").read_text(encoding="utf-8")
    assert "torch==2.16.0+cpu" in locks, "锁文件未固定 CPU 版 torch"
    assert not any(ln.startswith(("nvidia-", "cuda-", "triton=="))
                   for ln in locks.splitlines()), "锁文件仍含 CUDA 传递链"


def check_readme_single_instance_wording():
    """文档需求锁定：单实例表述与「不支持外部多实例」口径不得回退。"""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "坐实单实例" in readme
    assert "扩容要靠外部多实例" not in readme, "文档仍允许多实例共享卷"


def collect_checks():
    return [(name, obj) for name, obj in sorted(globals().items())
            if name.startswith("check_") and callable(obj)]


def main() -> int:
    passed, failed = [], []
    for name, fn in collect_checks():
        try:
            fn()
            passed.append(name)
            print(f"[PASS] {name}")
        except Exception as exc:
            failed.append((name, exc))
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
    print(f"\n需求锁定检查结果：{len(passed)} 通过 / {len(failed)} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
