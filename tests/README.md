# tests/ · 单元测试、独立静态检查与在线冒烟

自检拆成三层，聚合入口仍是 `python tests/selfcheck.py`（退出码 0 为全通过）；
单测模块由 `discover_unit_modules()` 自动发现 `tests/unit/test_*.py`，新增单测无需改模块清单：

| 路径 | 运行方式 | 内容 |
| --- | --- | --- |
| `unit/test_*.py` | `pytest tests/unit`（需装 pytest）或由聚合入口反射收集 | pytest 风格单测：配置语法/唯一来源/模板同步、端口 fail-fast、DTO 与响应构造、清洗与 15 条金额表驱动用例、规则匹配、知识库落库/只读/列漂移/原子回滚/源文件哈希、知识库自动同步（无变更不写库 / Excel 变更自动重灌 / 缺库与批次漂移自愈）、AI 助手八步编排、宣发索引语义等价、召回缓存与熔断、统计与采集旁路 |
| `unit/helpers.py` | 被单测导入 | 路径锚定、`eq()` 断言辅助、依赖前置探测、临时知识库构造（行数动态口径） |
| `static/check_structure.py` | `python -m tests.static.check_structure` | 结构不变量静态检查：AST 结构断言、文本约束、隔离子进程行为断言、部署脚本校验（降级状态机、包根零重依赖、路由 key 单一来源、run.sh 单实例检测、热重载缓存失效、快照装配与关闭顺序、旁路日志节流、时序关系与单一来源、两层背压、只读查询、诊断入口标注、自动同步与共用热重载路径、批次校验单一来源） |
| `static/check_requirements.py` | `python -m tests.static.check_requirements` | 需求锁定断言（与结构不变量分离）：已移除的导出侧标识符、不内置 CI、CPU 版 torch 锁、单实例文档措辞；换依赖版本或改文档措辞时随本文件一起评审 |
| `unit/test_regressions.py` | 由聚合入口自动发现 | 本轮修复的回归用例：熔断态不继承半开探测、超时排队任务可取消、语义资源进程级复用、语义缓存有界淘汰 |
| `selfcheck.py` | `python tests/selfcheck.py` | 依赖前置探测 + 自动发现单测模块 + 收集两类静态检查的聚合 runner，统一打印 PASS/FAIL 与退出码 |
| `smoke_chat_agent.py` | 需先启动服务 | 在线冒烟：5 个 POST 用例 + GET /api/callStat（默认取 `.env` 端口，统计旁路降级记 SKIP） |

```bash
python -m pip install -r requirements-dev.txt   # 可选：装 pytest 后可直接 pytest tests/unit
python tests/selfcheck.py                 # 全量（单测 + 结构不变量 + 需求锁定）
python -m tests.static.check_structure   # 只跑结构不变量静态检查
python -m tests.static.check_requirements  # 只跑需求锁定断言
python tests/smoke_chat_agent.py
# 覆盖目标地址时（默认端口自动取根 .env 的 WGT_PORT）：
WGT_SMOKE_BASE_URL=http://127.0.0.1:9100 python tests/smoke_chat_agent.py
```

`unit/` 的临时库全部建在 `tempfile` 目录，不污染各包 `runtime/`；
`smoke_chat_agent.py` 默认端口取根 `.env` 的 `WGT_PORT`，可用 `WGT_SMOKE_BASE_URL` 覆盖目标地址，
并校验响应字段形状（含 `content.class` 别名）与统计接口的分业务字段；统计旁路按设计降级
（`code=1, msg="统计查询失败"`）时记为 SKIP，不算主链路失败。仓库不内置 CI 工作流，
可将 `python tests/selfcheck.py` 接入外部流水线。
