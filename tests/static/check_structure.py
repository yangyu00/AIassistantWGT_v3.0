"""独立静态检查：结构断言、文本约束与隔离子进程行为断言。

不依赖 pytest，可单独运行：python -m tests.static.check_structure
也可由 python tests/selfcheck.py 汇总执行。
"""
import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def check_route_keys_single_source():
    """key 只由 src/route_keys.py 声明，各 re-export 与业务代码引用必须一致。"""
    import re
    from call_stat.business import BUSINESS_KEYS as CS_KEYS
    from services.routing import BUSINESS_KEYS as SVC_KEYS, ROUTE_KEYS as SVC_ROUTE_KEYS
    from src.route_keys import BUSINESS_KEYS, ROUTE_KEYS, RouteKey
    assert tuple(BUSINESS_KEYS) == ROUTE_KEYS
    assert tuple(CS_KEYS) == ROUTE_KEYS
    assert tuple(SVC_KEYS) == ROUTE_KEYS
    assert tuple(SVC_ROUTE_KEYS) == ROUTE_KEYS
    assert len(BUSINESS_KEYS) == len(set(BUSINESS_KEYS))
    assert tuple(sorted(BUSINESS_KEYS)) == tuple(
        sorted(v for k, v in vars(RouteKey).items() if k.isupper()))
    # 业务文件不得再出现裸 key 字面量（旧实现硬编码在 _hit / RouteHit 里）
    bad = []
    for rel in ("main.py", "services/assistant_service.py", "services/article_service.py"):
        for m in re.finditer(r'["\']((?:ai|article|script)[a-z_]*)["\']',
                             (ROOT / rel).read_text(encoding="utf-8")):
            bad.append((rel, m.group(1)))
    assert bad == [], bad


def check_bypass_guards():
    """结构断言（不再靠注释文字）：编排 finally 与 lifespan 关闭路径都有异常防护。"""
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    chat = funcs["chat_agent"]
    fin = [n for n in chat.body if isinstance(n, ast.Try) and n.finalbody]
    assert fin, "chat_agent 缺 finally"
    assert any(isinstance(n, ast.Try) and n.handlers for n in fin[0].finalbody), \
        "finally 旁路块缺异常防护"

    life = funcs["lifespan"]
    shutdown_calls = [n for n in ast.walk(life) if isinstance(n, ast.Call)
                      and isinstance(n.func, ast.Attribute)
                      and n.func.attr == "shutdown"]
    assert len(shutdown_calls) >= 2, "lifespan 未显式关闭两个旁路"
    handlers = [n for n in ast.walk(life) if isinstance(n, ast.ExceptHandler)]
    assert len(handlers) >= 4, "lifespan 启动/关闭路径异常防护不足"
    main_text = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "degrade()" in main_text, "旁路启动失败未显式降级"
    assert "_DISABLED" in (ROOT / "call_stat/counter.py").read_text(encoding="utf-8")
    assert "_BYPASS_DISABLED" in (ROOT / "req_log/collector.py").read_text(encoding="utf-8")

    # 行为断言（隔离子进程，避免污染自检进程内的旁路全局状态）：降级后主链路零 I/O
    code = """
import sys, sqlite3
sys.path.insert(0, %r)
import call_stat, req_log
call_stat.disable(); req_log.disable()
orig, n = sqlite3.connect, [0]
def counting(*a, **kw):
    n[0] += 1
    return orig(*a, **kw)
sqlite3.connect = counting
call_stat.record_http(); req_log.record_request(question='x')
assert n[0] == 0, n[0]
try:
    call_stat.query_stat(day='2026-12-28')
    raise AssertionError('降级后仍可查询')
except RuntimeError:
    pass
""" % str(ROOT)
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, f"降级状态机未生效：{proc.stderr}"


def check_package_lazy_exports():
    """行为断言：隔离子进程只导入包根，不得加载任何第三方重依赖。

    五个纯子模块包根不再有无消费点的 __getattr__ 转发层；仅 call_stat / req_log
    因 main.py 直接调包级 API 保留延迟导出，逐项验证 __all__ 可解析且无冗余导出。
    """
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import knowledge, matchers, services, call_stat, req_log, src, models; "
        "heavy = [m for m in ('fastapi','uvicorn','pydantic','loguru','openpyxl',"
        "'jieba','rapidfuzz','torch','sentence_transformers') if m in sys.modules]; "
        "assert not heavy, heavy" % str(ROOT)
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, f"包根 import 触发了重依赖：{proc.stderr}"

    from importlib import import_module
    for name in ("knowledge", "matchers", "services", "src", "models"):
        pkg = import_module(name)
        assert not getattr(pkg, "__all__", None), f"{name} 仍存在无消费点的转发层"
        assert not hasattr(pkg, "__getattr__"), f"{name} 仍存在无消费点的转发层"
    # 导出层不冗余：__all__ 与 _EXPORTS 同源、每项可解析；
    # 生产入口 main.py 直接调用的包级 API 必须都在 __all__ 里（无遗漏）。
    # 不再硬编码导出名单，加一个 main.py 真实消费的 API 也不会让自检失真。
    main_text = (ROOT / "main.py").read_text(encoding="utf-8")
    main_tree = ast.parse(main_text)
    for name in ("call_stat", "req_log"):
        pkg = import_module(name)
        allow = set(pkg.__all__)
        assert allow == set(pkg._EXPORTS), f"{name}.__all__ 与导出表不一致: {allow}"
        for attr in allow:
            assert hasattr(pkg, attr), f"{name}.__all__ 中 {attr} 无法解析"
        used = {n.attr for n in ast.walk(main_tree)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                and n.value.id == name}
        assert used <= allow, f"{name} 包级 API 未导出: {used - allow}"


def check_stat_api_shape():
    """统计接口异常保持 {code,msg,result} 形状，且同步查询不占事件循环。"""
    text = (ROOT / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    fn = next(n for n in tree.body
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "call_stat_api")
    assert len([n for n in ast.walk(fn) if isinstance(n, ast.ExceptHandler)]) >= 2
    src = ast.get_source_segment(text, fn)
    assert "to_thread" in src and '"result"' in src


def check_req_log_readonly():
    """请求采集只读自检：5 字段单一声明，不保留任何导出入口。"""
    from req_log.collector import FIELDS
    assert len(FIELDS) == 5
    main_text = (ROOT / "req_log/__main__.py").read_text(encoding="utf-8")
    assert "--export" not in main_text and "flush-url" not in main_text
    assert "--check" in main_text and "list_expired(" in main_text
    collector_text = (ROOT / "req_log/collector.py").read_text(encoding="utf-8")
    assert "_connect_ro" in collector_text
    assert "quote_identifier" in collector_text, "标识符引号应统一走 src.sqlite_util"
    assert "chr(34)" not in collector_text, "不得再手写 chr(34) 拼引号"
    assert "EXPORT_FIELDS" not in collector_text and "iter_day" not in collector_text


def check_money_single_source():
    """金额兜底正则只声明一处，专用抽取器行为由表驱动用例锁定。"""
    intent = (ROOT / "services/intent.py").read_text(encoding="utf-8")
    assert "re.compile" not in intent, "intent 层不应维护第二份正则"
    assert "FALLBACK_MONEY_PATTERN" in (
        ROOT / "matchers/money_extractor.py").read_text(encoding="utf-8")


def check_deploy_scripts():
    """部署脚本：单实例卷检测、CPU 边界、优雅停止、配置分发与需求锁定。"""
    run = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "assert_single_instance" in run and "exit 3" in run, "缺单实例卷检测"
    assert "--cpus=2" in run, "run.sh 缺 --cpus 边界"
    # 优雅停止窗口的数值单一来源是 src/timing.py::DOCKER_STOP_GRACE_SEC，
    # 不再把脚本里的秒数字面量钉成快照（关闭链变长时由时序不变量负责报错）。
    assert "docker stop --time" in run and "DOCKER_STOP_GRACE_SEC" in run, \
        "run.sh 未从统一时序常量取优雅停止窗口"
    code_lines = [ln for ln in run.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("--memory" in ln for ln in code_lines), \
        "语义模型常驻内存，不应再设 --memory 上限"
    # 配置分发：宿主 .env 只读挂入，镜像内不固化 .env，三者读同一份
    assert ".env:/app/.env:ro" in run, "根 .env 未以只读卷共享给容器内 main / HEALTHCHECK"
    ignore_lines = [ln.strip() for ln in
                    (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()]
    assert ".env" in ignore_lines, ".dockerignore 未排除 .env，改配置不重建会静默失效"
    # 「移除每日 AVL 导出侧 / 不内置 CI / 固定 CPU torch 版本」属于需求锁定，
    # 已迁到 tests/static/check_requirements.py，不再把合法演进误报成结构破损。


def check_readonly_task_guard():
    """一次性任务：只读卷 + 白名单 + 入口跳过重灌，不与常驻实例并发写库。"""
    run = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "WGT_READONLY_TASK=1" in run and "ro run --rm" in run
    assert "python -m req_log --check" in run and "exit 2" in run, "缺只读命令白名单"
    assert run.index("ro run --rm") < run.rindex("assert_single_instance"), \
        "一次性任务必须先于单实例检测退出，且不得挂可写卷"
    entry = (ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert "WGT_READONLY_TASK" in entry and 'exec "$@"' in entry


def check_admin_reload():
    """热重载端点与自动轮询共用 _reload_container：线程池重建、互斥、延迟释放都在位。"""
    text = (ROOT / "main.py").read_text(encoding="utf-8")
    assert '@app.post("/api/admin/reload")' in text
    tree = ast.parse(text)
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    src = ast.get_source_segment(text, funcs["_reload_container"])
    assert "to_thread" in src and "ServiceContainer.startup" in src
    assert "reload_lock" in src and "pending_closes" in src
    assert "adopt_protection_state" in src, "热重载必须让召回缓存随新库重建"
    assert "_close_container_after_grace" in text
    endpoint = ast.get_source_segment(text, funcs["admin_reload"])
    assert "_reload_container" in endpoint, "手动端点未复用共用重建路径"
    poll = ast.get_source_segment(text, funcs["_knowledge_poll_loop"])
    assert "_reload_container" in poll, "自动轮询未复用共用重建路径"
    life = ast.get_source_segment(text, funcs["lifespan"])
    assert "pending_closes" in life and "reload_lock" in life


def check_knowledge_auto_sync():
    """启动同步 + 运行中轮询都在位，且检测口径收敛到 knowledge.sync。"""
    text = (ROOT / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    life = ast.get_source_segment(text, funcs["lifespan"])
    assert "sync_if_changed" in life and "to_thread" in life, "缺启动同步"
    assert "knowledge_poll_task" in life and "poll_task.cancel()" in life, "轮询任务未创建/未收敛"
    poll = ast.get_source_segment(text, funcs["_knowledge_poll_loop"])
    assert "asyncio.sleep(POLL_INTERVAL_SEC)" in poll and "pending_reload" in poll
    assert "asyncio.CancelledError" in poll, "轮询任务必须可被 cancel 收敛"
    assert "to_thread" in poll, "检测 / 灌库不得占事件循环"

    sync = ROOT / "knowledge" / "sync.py"
    assert sync.exists(), "缺知识库自动同步模块"
    content = sync.read_text(encoding="utf-8")
    assert "verify_knowledge_db" in content and "build_knowledge_db" in content
    assert "POLL_INTERVAL_SEC = " in content
    from knowledge.sync import POLL_INTERVAL_SEC
    assert POLL_INTERVAL_SEC > 0, "轮询间隔须为正数"


def check_single_instance():
    """结构不变量：启动脚本必须做可写卷的并发占用检测。"""
    run = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "assert_single_instance" in run
    # 文档措辞的需求锁定见 tests/static/check_requirements.py


def check_lifespan_sidechannel_signatures():
    """lifespan 把分组配置下发给两个旁路，包级 startup 必须真的收得下这个参数。"""
    import inspect
    import call_stat
    import req_log
    text = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "start(cfg)" in text, "lifespan 未下发分组配置"
    for name, fn in (("call_stat.startup", call_stat.startup),
                     ("req_log.startup", req_log.startup)):
        sig = inspect.signature(fn)
        positional = [p for p in sig.parameters.values()
                      if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        assert positional, f"{name} 不接受配置参数，旁路会被永久降级"


def check_reload_cache_invalidation():
    """换库后召回缓存必须失效：只迁移熔断态，不迁移旧缓存。"""
    main = (ROOT / "main.py").read_text(encoding="utf-8")
    svc = (ROOT / "services/assistant_service.py").read_text(encoding="utf-8")
    assert "adopt_protection_state" in main and "adopt_runtime_state" not in main
    assert "def adopt_protection_state" in svc
    assert "OrderedDict(other._cache)" not in svc
    assert "self.breaker.adopt(other.breaker)" in svc


def check_container_close_order():
    """关闭顺序：先在途召回收敛，再释放向量资源；装配走单连接快照。"""
    text = (ROOT / "services/container.py").read_text(encoding="utf-8")
    assert text.index("self.executor.shutdown(wait=True") < text.index("self.vector.close()")
    assert "load_snapshot" in text and "load_articles(" not in text
    reader = (ROOT / "services/reader.py").read_text(encoding="utf-8")
    assert "def load_snapshot" in reader and 'conn.execute("BEGIN")' in reader
    util = (ROOT / "src/sqlite_util.py").read_text(encoding="utf-8")
    assert "def assert_same_batch" in util and "批次不一致" in util
    assert "assert_same_batch" in reader and "assert_same_batch" in (
        ROOT / "knowledge/loader.py").read_text(encoding="utf-8"), "批次校验必须两侧共用单一实现"


def check_runtime_volume_guard():
    """单实例检测覆盖 4 个可写卷；xlsx 只读卷、镜像手动构建约定与入口诊断在位。"""
    run = (ROOT / "run.sh").read_text(encoding="utf-8")
    for vol in ("knowledge/runtime", "call_stat/runtime", "req_log/runtime", "$(pwd)/log"):
        assert vol in run, f"run.sh 缺卷 {vol}"
    assert "for runtime_vol in" in run
    assert "knowledge/xlsx:/app/knowledge/xlsx:ro" in run
    # 镜像重建/导入由部署侧手动完成：脚本只做只读检查，不构建、不提供重建开关
    # （echo 提示里的 docker build 示例不是命令，故按行首匹配）
    import re
    assert "docker image inspect" in run, "run.sh 缺少镜像存在性检查"
    assert not re.search(r'^\s*docker build\b', run, re.M), "run.sh 不应构建镜像"
    assert "WGT_REBUILD" not in run, "run.sh 不应提供重建开关"
    entry = (ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert "check_output" in entry and "printf '%s\\n' \"$check_output\"" in entry


def check_throttled_bypass_logs():
    """两个旁路的落库失败日志都有节流，且连续失败退避不被信号绕过。"""
    coll = (ROOT / "req_log/collector.py").read_text(encoding="utf-8")
    assert "_FLUSH_ERROR_LOG_INTERVAL_SEC" in coll and "_warn_flush_failure" in coll
    assert "self._stop.wait(wait_sec)" in coll
    counter = (ROOT / "call_stat/counter.py").read_text(encoding="utf-8")
    assert "_FLUSH_ERROR_LOG_INTERVAL_SEC" in counter
    assert "未 startup" in counter


def check_timing_invariants():
    """时序数值单点声明、大小关系有断言，各消费模块不再自带硬编码。"""
    from src import timing
    assert (timing.RECALL_TIMEOUT_SEC < timing.OLD_CONTAINER_GRACE_SEC
            < timing.RELOAD_MIN_INTERVAL_SEC <= timing.POLL_INTERVAL_SEC)
    assert timing.REQ_LOG_FLUSH_INTERVAL_SEC < timing.CALL_STAT_FLUSH_INTERVAL_SEC
    text = (ROOT / "src/timing.py").read_text(encoding="utf-8")
    assert "assert RECALL_TIMEOUT_SEC" in text, "大小关系缺运行期断言"
    for rel in ("main.py", "knowledge/sync.py", "services/assistant_service.py",
                "call_stat/counter.py", "req_log/collector.py"):
        content = (ROOT / rel).read_text(encoding="utf-8")
        assert ("from src import timing as _TIMING" in content
                or "from src.timing import" in content), f"{rel} 未接入统一时序常量"
    sync = (ROOT / "knowledge/sync.py").read_text(encoding="utf-8")
    assert "= 30.0" not in sync, "轮询间隔不得在消费模块重复声明数值"


def check_recall_backpressure():
    """两层背压与可取消提交在位，在途数可被观测。"""
    svc = (ROOT / "services/assistant_service.py").read_text(encoding="utf-8")
    assert "asyncio.wrap_future" in svc, "超时 cancel 未传播到底层 Future"
    assert "def inflight" in svc and "_inflight_lock" in svc
    assert "on_backpressure" in svc and "self.inflight() >= self.recall_limit" in svc
    assert "_probe_inflight = False" in svc, "adopt 必须清掉半开探测标志"
    assert ("recall_inflight" in
            (ROOT / "services/container.py").read_text(encoding="utf-8"))


def check_shared_text_patterns():
    """宣发关键字分隔符写入侧 / 在线侧同源，不再各写一份 re.compile。"""
    assert "KEYWORD_DELIMITER_PATTERN" in (
        ROOT / "src/text_patterns.py").read_text(encoding="utf-8")
    for rel in ("services/article_service.py", "knowledge/loader.py"):
        content = (ROOT / rel).read_text(encoding="utf-8")
        assert "from src.text_patterns import KEYWORD_DELIMITER_PATTERN" in content
        assert "re.compile" not in content, f"{rel} 仍自带分隔符正则"


def check_knowledge_db_path_single_source():
    """知识库路径由唯一装配出口下发，写入侧入口与轮询不再回落第二套默认。"""
    km = (ROOT / "knowledge/__main__.py").read_text(encoding="utf-8")
    assert 'load_settings()["services"]["KNOWLEDGE_DB_PATH"]' in km
    assert "default=str(DB_PATH)" not in km, "工具入口仍用写入侧自带路径"
    sync = (ROOT / "knowledge/sync.py").read_text(encoding="utf-8")
    assert "db_path = Path(db_path) if db_path else" not in sync
    assert "if db_path is None" in sync, "轮询/启动同步必须显式下发路径"
    life = (ROOT / "main.py").read_text(encoding="utf-8")
    assert 'settings["services"]["KNOWLEDGE_DB_PATH"]' in life


def check_semantic_cache():
    """语义模型 / 向量矩阵进程级复用，热重载不重复 encode 全量名称库。"""
    v = (ROOT / "matchers/vector_matcher.py").read_text(encoding="utf-8")
    assert "_SEMANTIC_CACHE" in v and "def _cache_key" in v
    assert "命中进程级缓存" in v
    assert "def close" in v


def check_error_handlers_injected():
    """公共设施层不反向依赖业务层，异常响应构造由装配层注入。"""
    ex = (ROOT / "src/exceptions.py").read_text(encoding="utf-8")
    assert "from services" not in ex
    assert "register_errors_handlers(app: FastAPI, error_response)" in ex
    assert "register_errors_handlers(app, error_response)" in (
        ROOT / "main.py").read_text(encoding="utf-8")


def check_stat_readonly_query():
    """统计查询用只读连接，不再对纯查询反复执行 WAL PRAGMA。"""
    s = (ROOT / "call_stat/storage.py").read_text(encoding="utf-8")
    assert "def _connect_ro" in s
    q = s.split("def query(", 1)[1]
    assert "_connect_ro()" in q and "self._connect()" not in q


def check_diagnostic_entrypoints():
    """仅自检消费的读取入口显式标注；生产装配只走 load_snapshot。"""
    assert "自检 / 诊断入口" in (ROOT / "services/reader.py").read_text(encoding="utf-8")
    c = (ROOT / "services/container.py").read_text(encoding="utf-8")
    assert "load_snapshot" in c and "load_articles(" not in c


def check_shutdown_bounds():
    """关闭链逐段有界，且总上界小于容器优雅停止窗口（数值由时序模块断言）。"""
    from src import timing

    main = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "_bounded_shutdown" in main and "asyncio.wait_for" in main
    assert "asyncio.wait(" in main, "旧容器延迟关闭任务缺少整体超时"
    assert "SHUTDOWN_TOTAL_TIMEOUT_SEC" in (
        ROOT / "src/timing.py").read_text(encoding="utf-8")
    assert "DOCKER_STOP_GRACE_SEC" in (ROOT / "run.sh").read_text(encoding="utf-8")
    assert timing.SHUTDOWN_TOTAL_TIMEOUT_SEC < timing.DOCKER_STOP_GRACE_SEC


def check_semantic_cache_bounded():
    """语义模型/矩阵缓存必须有淘汰入口，不能只增不减。"""
    v = (ROOT / "matchers/vector_matcher.py").read_text(encoding="utf-8")
    assert "OrderedDict" in v and "def _cache_put" in v
    assert "popitem(last=False)" in v and "_SEMANTIC_CACHE_MAX_ENTRIES" in v
    from matchers import vector_matcher as vm
    assert vm._SEMANTIC_CACHE_MAX_ENTRIES >= 1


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
    print(f"\n静态检查结果：{len(passed)} 通过 / {len(failed)} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
