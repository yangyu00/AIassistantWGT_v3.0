# AIassistantWGT v3.0 · 工程化重构版

本仓库是对 `yangyu00/AIassistantWGT_v3.0`（master 分支源码包）的**工程化重构**，
规格与分层方式模仿 `yangyu00/AIassistantCRM_v5.0`：全局规格 + 各组件详细契约 + 自检与部署。
本次只做工程化重构，**版本固定为 3.0，不升版**；下文「原始实现」指 2026-11-25 的 init 提交代码。

业务定位不变：面向「网格通」的 AI 助手后端服务，**不做生成式问答**，而是把一线人员
输入的自然语言路由成前端可直接使用的业务展位 ID、文章 ID 或电话号码，并附带结构化
参数（手机号、金额、图文链接等）。**对外接口契约与原始实现保持一致**，知识库 xlsx 原样
迁入，匹配逻辑与顺序保持一致；改造集中在配置、分层、生命周期、可观测性、部署与自检。

---

## 1. 系统组成与运行进程

| 侧 | 包 / 入口 | 进程数 | 职责 |
| --- | --- | --- | --- |
| 写入侧 | `python -m knowledge`（手动入口） | 0（一次性） | 读 `knowledge/xlsx/*.xlsx` → 写 `knowledge/runtime/knowledge.db`（双套表原子切换）；正常部署由在线进程自动调用同一套 `knowledge.loader` 逻辑 |
| 在线侧 | `python main.py` | 1 | FastAPI 在线 API（默认 `0.0.0.0:7878`，端口由项目根 `.env` 的 `WGT_PORT` 配置），只读业务表装配内存索引，并负责知识库启动同步与运行中轮询 |
| 在线侧任务 | `knowledge/sync.py` + `_knowledge_poll_loop` | 0（进程内 asyncio 任务） | 启动时同步一次；之后每 30s 只读比对 `source_hash`，Excel 变更则全量重灌并自动热重载索引 |
| 在线侧模块 | `call_stat/` | 0（进程内 + 1 刷盘线程） | HTTP 访问按天计总量，主链路按命中终点计分业务量，阈值置信号 / 5s 定时 / shutdown / atexit 四路刷盘，落库只在后台线程发生，落 `call_stat/runtime/call_sum.db`；同线程每小时清理 365 天前按天行 |
| 在线侧模块 | `req_log/collector.py` | 0（进程内 + 1 刷盘线程） | 请求采集：一次请求一行，有界内存缓冲（上限 10000 行）+ 后台批量落 `req_log_YYYYMMDD` 表（达批次只置信号），最多保留 30 天，进程内每小时清理过期表，落库持续失败时指数退避 |

**部署时只有 1 个常驻服务进程（在线侧）**：写入侧不再是独立常驻进程，其逻辑由在线进程
在启动同步与轮询任务中调用；容器内 `docker-entrypoint.sh` 仍先做一次只读校验 / 按需重灌，
与在线进程的启动同步构成幂等双保险，再 `exec` 在线侧，对外只呈现一个容器进程树。

**配置分发**：根 `.env` 不进镜像（`.dockerignore` 排除），由 `run.sh` 以只读卷挂到
`/app/.env`；宿主 `run.sh` 的 `resolve_port()`、容器内 `main.py` 的 `load_settings()` 与
`Dockerfile HEALTHCHECK` 的 `resolve_port()` 读同一份文件，不会出现「宿主 `-p` 映射新端口、
容器仍监听旧端口而健康检查照常通过」的错配。改配置后重跑 `./run.sh`（优雅停止并重建容器）
即生效；进程内只在导入期读一次，运行中改文件不影响已启动进程。

**坐实单实例**：这不是「暂时只跑一个」，而是明确的部署约束。`run.sh` 的
`assert_single_instance()` 在启动前逐一检查 4 个可写运行时卷（`knowledge/runtime`、
`call_stat/runtime`、`req_log/runtime`、`log`）是否被其它运行中容器挂载，发现即以退出码 3
拒绝启动；xlsx / 模型为只读卷，不参与该检测。`call_stat` / `req_log` 的 SQLite
产物与进程内缓冲都不做跨实例聚合。横向扩容（多实例 + 负载均衡）不在支持范围。

业务与计数数据的写入边界：在线**业务链路**只读 `knowledge/runtime/knowledge.db`；
唯一允许写该文件的是在线进程内由 `knowledge.sync` 调用的 `knowledge.loader` 全量重灌
（双套表原子切换，同步检测与灌库都在线程池，不占事件循环），不复制写入逻辑、不常驻新进程。
在线进程允许写的其它产物只有旁路 `call_stat/runtime/call_sum.db`、
`req_log/runtime/req_log.db` 与项目根 `log/INFO_YYYY-MM-DD.log` / `ERROR_YYYY-MM-DD.log`。
两个旁路都不在请求线程里直接落库：统计走增量缓冲、采集走内存队列，达阈值 / 批次
只置信号唤醒各自后台线程批量写；主链路 `finally` 整段有异常防护。旁路启动失败时
由 `main.py` 调 `disable()` 永久降级：统计不再累计无刷盘线程消费的增量，采集不再
走离线退化分支在请求线程连 SQLite；运行时故障也只降级旁路，不会覆盖正常响应、
不会拖垮在线服务启动。
（按天轮转、保留 7 天，是日志产物，不参与业务数据流）。各包配置与运行时产物按
`__file__` 锚在包目录内，与启动 CWD 无关。

依赖清单与安装命令见 `requirements.txt`（`python -m pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt`）：
Python 3.12（与 `Dockerfile` 基础镜像一致；锁定的 `fastapi` / `starlette` / `uvicorn` / `RapidFuzz` 要求 `>=3.11`）；顶层依赖均带 `<` 上界，具体版本由同目录 `constraints.txt` 锁定
（`requirements.txt` 通过 `-c` 自动加载，容器与 CI 共用同一份解析结果）；
在线侧 `fastapi>=0.100` / `uvicorn` / `pydantic>=2` / `loguru`；
写入侧 `openpyxl`（`knowledge/loader.py` 在 `_read_rows()` 内延迟加载）；
匹配器 `jieba` / `rapidfuzz`（同样延迟加载；rapidfuzz 为 C 实现）；
金额抽取为纯标准库专用规则；冒烟脚本 `requests`。
`sentence-transformers` / `torch` 是**必需**重依赖（语义召回必需），随 `requirements.txt`
一并安装并由 `constraints.txt` 锁定；**只用 CPU 版**：`torch` 锁为 `2.16.0+cpu`，
由 `Dockerfile` 的 `--extra-index-url https://download.pytorch.org/whl/cpu` 提供，
不带 CUDA 13 / `nvidia-*` / `triton` 传递链，镜像体积与构建时间显著低于默认 PyPI wheel。
模型由部署侧放到宿主机 `matchers/models/`，`run.sh` 把它只读挂载到 `/app/matchers/models`
（见第 7 节），不进镜像。依赖或模型目录缺失时仍会降级为「规则 + 精确 + 模糊字符串」召回并告警，
服务照常启动，但视作部署不完整，应检查启动日志与 `summary()` 的 `semantic_available`。
模型目录键名为 `VECTOR_MODEL_DIR`，获取渠道 / 责任人由部署侧提供（占位）。

import 边界：五个纯子模块包（`matchers` / `knowledge` / `services` / `src` / `models`）
包根为空包，顶层零 I/O、零第三方依赖，不再维护无消费点的 `__getattr__` 转发导出层，
业务代码一律直接引子模块；仅 `call_stat` / `req_log` 因 `main.py` 直接调包级
`startup()` / `record_*()` / `disable()` / `shutdown()` 保留延迟导出，两份同构的
`__getattr__` 转发逻辑收敛到 `src/lazy_export.make_getattr()`，导出名与 `__all__` 同源。
第三方库一律在入口函数内延迟加载；`src/exceptions.py` 的响应构造函数由 `main.py` 注入，公共设施层不再以任何形式
反向依赖业务层。`src/timing.py`（时序常量唯一声明，含大小关系断言）、
`src/text_patterns.py`（写入侧 / 在线侧共用的关键字分隔符）、
`src/route_keys.py`（终点 key 唯一声明）、
`src/schema.py`（知识库表结构唯一声明）、`src/config_loader.py`（配置装配模板）、
`src/log_util.py`（统一日志出口，loguru 在
`configure_logging()` / `safe_log()` 内导入）同为顶层纯标准库模块；
`src/sqlite_util.py` 的 `quote_identifier` 由写入侧、在线只读侧与请求采集侧共用，
`assert_same_batch` 由写入侧 `verify_knowledge_db()` 与在线侧 `startup_check()` 共用，
批次一致性只有一份口径。
仅 `src/exceptions.py` 顶层 `from fastapi import ...`、`models/dtos.py` 顶层
`from pydantic import ...`、`main.py` 顶层 `import fastapi / uvicorn` 在 import 期需要第三方库。

时区口径（运行约束）：调用量按天计数（`call_stat/counter.py` 用 `datetime.date.today()`）、
请求采集按天分表与过期清理、在线日志按天轮转
（`rotation="00:00"`）都取进程本地时间。容器镜像在 `Dockerfile` 设
`TZ=Asia/Shanghai`（固化在镜像层，改 `.env` 不影响）；若把部署环境的 TZ 改掉，
需保证容器内本地时区与数据日口径一致，否则跨天计数、采集切分与日志切分会偏移。
仅按 Linux / Unix 部署路径验证。

---

## 2. 目录结构

| 路径 | 职责 |
| --- | --- |
| `main.py` | 在线 API：入参校验、lifespan 装配、请求级编排、响应组装；端口由 `app_config.load_settings()` 在模块导入期装配后写入 `FASTAPI_CONFIG`（`resolve_port()` 供 `run.sh` / HEALTHCHECK / 冒烟用） |
| `app_config.py` | 全项目唯一配置装配：19 键键表、默认值、`load_settings()` 分组出口与 `resolve_port()` fail-fast |
| `src/` | 公共设施：日志初始化、异常处理器、`.env` 语法解析、配置装配模板、SQLite 标识符/连接配置、路由 key 唯一声明、知识库表结构唯一声明（`schema.py`）、包根延迟导出共享（`lazy_export.py`） |
| `models/` | `AbilityCode` 枚举、请求/响应 DTO |
| `services/` | 在线业务层：只读知识库（含列漂移校验）、服务容器、路由 re-export、缴费意图、宣发检索、AI 助手编排、统一响应构造 |
| `matchers/` | 匹配算法层：文本清洗、中文金额规则抽取器、规则匹配器、向量匹配器 |
| `knowledge/` | 写入侧：`registry.json` + `xlsx/` + `loader.py`（Excel → SQLite）+ `sync.py`（变更检测 / 按需重灌），以及 `runtime/` 产物 |
| `call_stat/` | 调用量统计模块（代码与运行时产物在包内，配置统一在根 `.env`） |
| `req_log/` | 请求采集（按天分表、最多 30 天，代码与产物在包内，配置统一在根 `.env`） |
| `knowledge/xlsx/` | 写入侧唯一输入目录（随仓库提交，4 个 xlsx 原样迁入） |
| `*/runtime/` | 各写入侧 / 统计模块的运行时数据目录（`.gitignore` 忽略，保留 `.gitkeep`） |
| `tests/` | `unit/`（pytest 风格单测）、`static/`（独立静态检查）、`selfcheck.py` 聚合入口与在线冒烟 |
| `.dockerignore` / `Dockerfile` / `docker-entrypoint.sh` / `run.sh` | 部署材料 |
| `constraints.txt` | 依赖版本锁，由 `requirements.txt` 的 `-c` 自动加载 |
| `.env` / `.env.example` | 全项目唯一实际配置（19 键）与带注释的键模板 |
| `how_to_run.txt` | 运行与自检速查 |

---

## 3. 数据流

```
knowledge/xlsx/*.xlsx ──> knowledge.loader.build_knowledge_db ──> knowledge/runtime/knowledge.db
        │                    ▲（双套表原子切换）                          │（单连接只读事务快照）
        │              knowledge.sync.sync_if_changed                 services/reader.py::load_snapshot
        │                ▲ 启动同步一次 + 每 30s 轮询                   ┤ 校验表齐备 + 同批次 + 水位行数
        └── source_hash 比对 ┘                                          一次性读出 4 张表 ──> ServiceContainer
                    │ 检测到变更：重灌后自动 _reload_container()                       │
 POST /api/chat_agent ──> main.py ──> container.article / container.assistant ──> 响应
                              │
                              ├──> call_stat/runtime/call_sum.db（旁路缓冲刷盘：call_sum 总量 + call_business_sum 分业务）
                              ├──> req_log/runtime/req_log.db（旁路内存队列 + 后台批量写：按天分表，一次请求一行）
                              └──> log/INFO_*.log、log/ERROR_*.log（在线进程日志，非业务数据）

 POST /api/admin/reload ──┐
 自动轮询检测到变更 ──────┴──> _reload_container() → ServiceContainer.startup() 重建索引/规则/向量
   ──> 原子替换 app.state.container，旧容器延迟 5s 释放（限频/失败由轮询下一轮重试）
```

物理布局约定：`knowledge.db` 内 4 张业务表 `articles` / `class7_rules` /
`class1_rules` / `names`，另有 `_knowledge_meta` 批次水位表（写入侧维护、在线侧按同名
只读），字段 `table_name / batch / row_count / updated_at / source_hash`（在线侧只读取前 4 列）。每张表双套切换：
暂存套 `<table>_stage`、上一套 `<table>_old`，在线侧读的当前套始终是 `<table>`。
各组 `RENAME` 与 `_knowledge_meta` 水位/源文件哈希推进在显式 `BEGIN IMMEDIATE`
事务里提交（`_next_batch()` 在事务内先算一次全局批号 = `MAX(batch)+1`，循环里所有表共用，
让「四表同批次」成为写入侧保证的不变量，某表批次被改坏时下一轮重灌也能自愈）；
Python sqlite3 的隐式事务不覆盖 DDL，`with conn:` 不能保证回滚，导入失败时
当前套不动、整组 DDL 可回滚；磁盘需容纳当前套 + stage 套两份。写入连接默认
`WAL + synchronous=NORMAL`；若文件系统不支持 WAL 共享内存，`src/sqlite_util.py`
会告警并回落 `journal_mode=DELETE`，写入侧与统计模块仍可运行。
回落 `DELETE` 也失败或 `synchronous=NORMAL` 设置失败时只告警、沿用连接当前设置，
不因 PRAGMA 配置语句直接 fail-fast；后续真实写入报错再暴露。

表名清单与列顺序的唯一声明是 `src/schema.py`：写入侧 `knowledge/registry.json` 只补充
file / sheet / read_by 输入声明，`knowledge.loader.load_registry()` 强制校验两者一致（含表顺序），
在线侧 `services/reader.py` 从同一 schema 生成期望值，不再各维护一份字面量；业务层代码 / 配置
仍互不引用。库路径统一由在线侧 `app_config.load_settings()["services"]["KNOWLEDGE_DB_PATH"]` 给出，
`knowledge.sync` 的启动同步与轮询都显式接收该路径（`sync_if_changed()` 缺省直接报错，
不再回落写入侧默认路径），`python -m knowledge` 的 `--db` 缺省也取同一装配结果，
避免与写入侧默认路径漂移，唯一交集是磁盘上的 `knowledge.db` 文件。
`services/reader.py` 的 `startup_check()` 与四个 `load_*()` 已显式标注为自检 / 诊断入口，
生产装配只走 `load_snapshot()` 的单连接快照。改列声明只需改 `src/schema.py` 并同步 `knowledge/registry.json`
（不一致立即 `RegistryError`），改库路径仍看 `app_config.py`；
`services/reader._startup_check_on()` 会用 `PRAGMA table_info` 校验磁盘库与 schema 的列集合，并校验四张表
`_knowledge_meta.batch` 同批次，漂移即 fail-fast，不会拖到运行时报 `OperationalError` 或
静默错配；在线装配统一走 `reader.load_snapshot()`：单 `mode=ro` 连接上 `BEGIN` 只读事务，
自检与 4 张表读取共享同一份库快照，避免并发重灌时装出跨批次混合索引。写入侧
`knowledge.loader.verify_knowledge_db()` 以同口径校验表齐备、列集合、同批次与水位行数，
另比对各表 xlsx 的 `source_hash`，使内容变更但行数不变时 `--check` 与自动同步都能检出。
`knowledge.sync.sync_if_changed()` 是启动同步与轮询共用的唯一检测入口：校验失败即调
`build_knowledge_db()` 全量重灌，随后由 `main.py` 走共用热重载路径重建索引；
`--check` 与灌库完成后还会按阈值告警重复关键字，只诊断不阻断。

本工程不提供导出侧，业务包之间不互相读取对方配置；自动同步的库路径由 `main.py`
显式下发，不在写入侧自行解析根 `.env`。

---

## 4. 配置来源

**唯一来源**：项目根 `.env`（19 键），唯一装配出口 `app_config.load_settings()`。

**容器里这一份文件怎么到**：`.dockerignore` 排除 `.env`，镜像内不含配置；`run.sh` 把宿主根
`.env` 只读挂到 `/app/.env`，因此宿主脚本、容器内在线进程、镜像 HEALTHCHECK 共享同一份。
改配置重跑 `./run.sh`（脚本优雅停止再重建容器）后生效；`docker restart` 既不重算 `-p`
映射也不重读进程内已装配的 settings。一次性只读任务同样挂这份 `.env`，但所有产物卷只读。

原先「根 + 4 个包各一份 `.env` / `config.py`」的碎片化配置面已收敛：键表与默认值只声明在
`app_config.DEFAULTS`，`.env.example` 是同一键表的带注释模板，二者逐键同值由自检锁定。

| 作用域 | 键数 | 装配结果 | 消费方 |
| --- | --- | --- | --- |
| 在线服务端口 | 1 | `settings["app"]["PORT"]` / `resolve_port()` | `main.py`、`run.sh`、`Dockerfile HEALTHCHECK` |
| 匹配器 | 4 | `settings["matchers"]` | `ServiceContainer` → `VectorMatcher` |
| 在线业务层 | 10 | `settings["services"]` | `ServiceContainer`、`AssistantService` |
| 调用量统计 | 2 | `settings["call_stat"]` | `CallCounter` / `StatStorage` |
| 请求采集 | 2 | `settings["req_log"]` | `RequestLogBuffer` / `list_expired` |
| 维表写入 | 4 张表声明 | `knowledge/registry.json` | `knowledge.loader.load_registry()` |

`load_settings()` 在 `main.py` 模块导入期读一次根 `.env`，产出 5 组已解释类型的配置；
lifespan 复用该结果，`main.py` 把各组下发给服务容器与两个旁路。语法由
`src/env_reader.py` 统一实现：只认整行 `#` 注释与 `KEY=VALUE`，不支持引号、行内注释、
`${VAR}` 插值；**不读系统环境变量**。缺文件告警 / 默认值合并 / 数值区间校验由
`src/config_loader.py` 统一装配；缺键静默回落 `app_config.DEFAULTS`，仅显式非法值告警并
回落该项，端口显式非法值则启动 `ValueError` fail-fast。配置在进程生命周期内固定，运行中改
`.env` 不影响已启动进程，重启后生效（知识库内容可用 reload 端点热更新，见第 7 节）。

关键键名（分组仅用于说明，全部写在同一个 `.env` 里）：

- app：`WGT_PORT`（默认 7878）。`main.py` 的 `FASTAPI_CONFIG["port"]` 与 `run.sh` 的 `-p`
  映射都取这一份值；改端口只改这一行并重跑 `./run.sh`（先按 `src/timing.py` 的
  `DOCKER_STOP_GRACE_SEC` 优雅停止旧容器、
  再重建）后生效，`docker restart` 不重算 `-p` 映射。刻意不传 `--env-file` 与
  `-e WGT_PORT`，避免创建容器时固化配置。
- 匹配器组：`VECTOR_MODEL_DIR`（默认 `models/paraphrase-multilingual-MiniLM-L12-v2`，
  相对 `matchers/` 包目录锚定；容器内由 `run.sh` 只读挂载到同路径）、`VECTOR_ENABLED`（1）、`VECTOR_SIMILARITY_THRESHOLD`（0.7）、
  `FUZZY_SCORE_THRESHOLD`（40）。
- 在线业务组：`KNOWLEDGE_DB_ROOT`（`knowledge/runtime`，按项目根锚定）、
  `KNOWLEDGE_DB_FILENAME`、`RECHARGE_SLOT_ID`（`445985697623441408`）、`FUZZY_TOP_K`（10）、
  `EXECUTOR_MAX_WORKERS`（16）、`RULE_MATCH_CLEANED_TEXT`（1）、
  `ARTICLE_PHONENUM_IN_OTHER`（1）、`RECALL_CACHE_SIZE`（512）、
  `RECALL_BREAKER_FAILURES`（3）、`RECALL_BREAKER_COOLDOWN_SEC`（5.0）。
- 统计组：`CALL_STAT_FLUSH_THRESHOLD`（100）、`CALL_STAT_DB_FILENAME`。
  分业务统计不新增配置键：
  10 个 key 唯一声明在 `src/route_keys.py::RouteKey`，`call_stat/business.py` 与
  `services/routing.py` 只做 re-export，静态检查禁止业务代码出现裸 key 字面量。
- 采集组：`REQ_LOG_DB_FILENAME`、`REQ_LOG_RETENTION_DAYS`（30）。不配置 SFTP。

数值键的合法区间由 `app_config.load_settings()` 经 `src/config_loader.py` 的
`int_in_range()` / `float_in_range()` 统一校验，越界或非数值即告警并回落该项默认值：
`WGT_PORT` 1~65535（显式非法值由 `resolve_port()` 抛 `ValueError` fail-fast）、
`VECTOR_SIMILARITY_THRESHOLD` 0.0~1.0、`FUZZY_SCORE_THRESHOLD` 0.0~100.0、
`FUZZY_TOP_K` 1~1000、`EXECUTOR_MAX_WORKERS` 1~128、`RECALL_CACHE_SIZE` 0~100000、
`RECALL_BREAKER_FAILURES` 1~1000、`RECALL_BREAKER_COOLDOWN_SEC` 0.1~3600.0、
`CALL_STAT_FLUSH_THRESHOLD` 1~1000000、`REQ_LOG_RETENTION_DAYS` 1~3650。

分业务 key 的取值唯一声明在 `src/route_keys.py::RouteKey`（`BUSINESS_KEYS` 与 `ROUTE_KEYS` 同源，10 个），
`call_stat/business.py` 与 `services/routing.py` 只做 re-export：

| key | 含义 |
| --- | --- |
| `script` | abilityCode=0 话术（已废弃） |
| `ai_phone` | class=3 纯手机号 |
| `ai_class7` | class=7 特殊展位 |
| `ai_class1` | class=1 精准话术规则 |
| `ai_exact` | class=1 名称库精确匹配 |
| `ai_recharge` | class=1 缴费/充值固定展位 |
| `ai_fuzzy` | class=1/4 多路召回 |
| `ai_fallback` | AI 助手兜底 |
| `article_hit` | class=2 宣发命中 |
| `article_fallback` | 宣发兜底 |

`GET /api/callStat` 的 `business` 参数与 `byBusiness` 的键集合都取这 10 个值；
`call_stat/counter.py::_validate()` 对不在集合内的值报「未知 business」，`record_business()` 同样校验。

---

## 5. 在线 API 契约

### POST /api/chat_agent

请求体（`ChatRequestDTO`，pydantic v2）：

```json
{"question": "15020868271 交400话费", "user": "网格通", "abilityCode": 1,
 "phonenum": "13800138000", "user_id": "test_user_001",
 "label1": "", "label2": "", "history": []}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `question` | str | 是 | 用户输入的文字（最长 1000 字符，超长按参数校验错误返回） |
| `user` | str，固定 `"网格通"` | 是 | 身份标识，`Literal` 强校验 |
| `abilityCode` | int 枚举 | 是 | 0 话术（已废弃）/ 1 AI 助手 / 2 宣发 |
| `user_id` | str | 否 | 用户 ID（当前未参与匹配，只落采集日志） |
| `phonenum` | str | 否 | 电话号，`other.phoneNumber` 的兜底来源 |
| `label1` / `label2` | str | 否 | 历史话术能力字段，现在未参与匹配 |
| `history` | `List[List[str]]` | 否 | 历史聊天记录，默认 `[]` |

成功响应形状与原始实现一致：

```json
{"question": "...", "code": 0, "msg": "success",
 "content": {"type": "success", "answer": "445985697623441408", "class": 1,
             "other": {"phoneNumber": "15020868271", "money": "400"}}}
```

`content.class` 决定前端如何消费 `answer`：
`0` 话术（空串，已废弃）/ `1` 单一常规展位跳转 / `2` 智能宣发 /
`3` 电话号 / `4` 多个常规展位跳转（逗号分隔）/ `7` 单一特殊展位跳转。

`content.other` 的三种形态：**AI 助手**为 `OtherInfo` 对象
`{"phoneNumber": "...", "money": "..."}`；**宣发命中**为 JSON **字符串**
`{"imagelink": "...", "jumplink": "...", "title": "...", "phoneNumber": "..."}`；
**兜底 / 异常**为 `None`。消费端需按 `class` 分支解析（此形状是历史契约，未改）。

参数校验失败统一返回 HTTP 200，处理器注册在
`src/exceptions.py::register_errors_handlers()`：

- `abilityCode` 缺失或取值错误 → `code=1, msg="abilityCode参数输入错误，请输入0或1或2"`
- 其余 `RequestValidationError` → `code=1, msg="参数校验错误"`
- 接口内部异常统一收敛为 `msg="未知的终点"`，同时在日志中记录错误与请求耗时

### GET /api/callStat

参数 `date=YYYY-MM-DD` 或 `month=YYYY-MM`，必须且只能提供一个；
可选 `business=<key>` 只筛某一业务。格式非法返回 `code=1`。

- 单日：`{"date":"2026-11-16","callCount":123,"byBusiness":{...补 0...}}`
- 整月：`{"month":"2026-11","days":[{"date":"2026-11-01",...}, ...]}`（补齐整月）
- 传 `business` 时 `callCount` 只给该业务量，响应带 `business` 回显

外层统一为 `{"code":0,"msg":"success","result":<上述对象>}`；`query()` 落库失败降级读
已落库数据，查询内部异常收敛为
`{"code":1,"msg":"统计查询失败","result":null}`，不会退化成 chat 响应形状。
两个口径分母不同：`callCount` 是 HTTP 访问次数（含本 GET），`byBusiness` 合计是
主链路命中次数；GET 自身计入总量但不产生分业务计数，且计数在 finally 阶段，
本次返回值不含本次请求。

### POST /api/admin/reload（知识库热重载）

改完 Excel 后**通常无需调用本端点**：在线进程每 `POLL_INTERVAL_SEC=30.0` 秒轮询
`source_hash`，检测到变更会自动重灌并走同一条 `_reload_container()` 路径重建索引。
本端点保留给"想立即生效 / 人工复核"的场景，与自动轮询共用同一把锁和同一套重建逻辑。

重建在线程池里重新执行
`ServiceContainer.startup(settings["services"], settings["matchers"])`，重建只读索引、
两个规则匹配器、向量矩阵与线程池，成功后原子替换 `app.state.container`。
`asyncio.Lock` 保证手动端点与自动轮询串行，两次重载至少间隔 `_RELOAD_MIN_INTERVAL_SEC=10.0` 秒
（大于旧容器 5s 释放窗口），过近请求返回 `code=1` 提示稍后重试，避免反复重建向量矩阵与线程池；
自动轮询被限频时会在下一轮继续重试，不会把"库已更新但索引还旧"的状态留在进程里。
构造失败返回 `code=1` 且旧容器保持不动（fail-fast）。替换前由
`AssistantService.adopt_protection_state()` 只承接熔断状态，召回 LRU 缓存随新库重建，
`summary()` 额外暴露 `recall_degraded_requests` 观测降级次数。
旧容器延迟 `_OLD_CONTAINER_GRACE_SEC=5.0` 秒（大于 2s 召回超时）再 `close()`，
在线程池里以 `wait=True` 等在途召回收敛后释放资源。
响应 `{"code":0,"msg":"success","summary": <container.summary()>}`。
该端点不走 chat_agent 编排，不计入 `call_stat` 口径。

### 请求采集（旁路，不改变上述响应契约）

每次进入 `POST /api/chat_agent` 编排的请求，先内存缓冲、再由后台线程批量落库地采集
`op_time, req_time, user_id, question, route_key` 五个字段，一次请求一行写进当天
`req_log_YYYYMMDD` 表；采集失败只记日志，响应不变。
存储采用每天新建一张表（最多 30 天）而非单表，便于按数据日整体查询与过期 DROP。
缓冲达 50 条只置信号由后台线程立即刷盘、定时 0.5s 兜底，两者都不在请求线程连库；
缓冲上限 10000 行，落库持续失败时后台线程指数退避（上限 10s）、回放超限丢弃并节流告警，
不会因磁盘故障把内存与错误日志拖爆；熔断/召回失败的降级次数在 `summary()` 里可观测。
`read_day` 里的 flush 只作用于**本进程**缓冲，落库失败保留缓冲行并只记日志。
过期表除 `startup()` 外，在线进程内每小时也会清理一次，不再只依赖外部 cron；
`python -m req_log --check` 只读列出按天表与过期表，不执行 DROP。

### GET /health

容器健康检查端点（`main.py`）：不碰业务库、旁路存储与计数，返回 `{"status": "ok"}`（HTTP 200）。
`Dockerfile` 的 `HEALTHCHECK` 以 `--interval=30s --timeout=3s --start-period=20s --retries=3`
调用 `app_config.resolve_port()` 从镜像内根 `.env` 解析 `WGT_PORT`，请求
`http://127.0.0.1:<port>/health`，以 `status == 200` 为通过条件。

---

## 6. 请求编排（main.py）

**装配时机**：`app_config.load_settings()` 在 `main.py` **模块导入期**执行（唯一一次读
`.env`），端口非法即 fail-fast；lifespan 内复用这份 `_SETTINGS`，不再二次读盘。

**lifespan startup**（顺序固定）：`configure_logging()` 注册按天轮转日志 →
`knowledge.sync.sync_if_changed(db_path)` 启动同步一次（线程池执行；库缺失 / Excel 已变更 /
水位或批次漂移时全量重灌，库有效则只读校验即返回，非容器部署也无需手动灌库）→
`ServiceContainer.startup(settings["services"], settings["matchers"])`：
先 `reader.load_snapshot()` 在单 `mode=ro` 连接 + `BEGIN` 只读事务里校验表齐备、
四表同批次与 `_knowledge_meta` 水位行数（失败直接抛异常让服务 fail-fast，不带病启动），
并在同一快照中读出 `articles` / `class7_rules` / `class1_rules` / `names`，
装配两个 `RuleMatcher`（条件与停止词构造时预编译）、
一个 `VectorMatcher`（语义模型 + 向量矩阵；缺依赖/模型时降级）、`ArticleService`（关键字倒排索引）、
`ThreadPoolExecutor(config["EXECUTOR_MAX_WORKERS"])`、`AssistantService`；
随后 `call_stat.startup()` 建表、打印当天已落库基数并启动 5s 定时刷盘线程、
`req_log.startup()` 建元表、清理过期按天表并启动 0.5s 刷盘 / 每小时清理线程；
两个旁路启动各自独立防护，任一失败调 `disable()` 永久降级该旁路，不影响在线服务启动。
最后创建 `_knowledge_poll_loop` asyncio 任务：每 `POLL_INTERVAL_SEC` 秒在线程池调
`sync_if_changed()`，检测到变更则重灌后走 `_reload_container()` 自动重建索引（与手动端点
共用锁；被限频 / 构造失败时 `pending_reload` 保证下一轮继续重试）。检测与重建解耦：
每轮独立比对 `source_hash`，reload 连续失败时 Excel 的后续变更也不会被饿死。启动时打印
`ServiceContainer.summary()`。

**shutdown**：先 `cancel()` 并 await 轮询任务，避免退出过程中还在重灌 / 重建容器；
`call_stat.shutdown()` 与 `req_log.shutdown()` 分别补齐不足阈值的尾部增量、
停刷盘线程后再刷净缓冲（uvicorn 的 SIGTERM 退出路径不经过 atexit，两者另注册 atexit 兜底）；
落库失败会把增量放回缓冲并只记日志，异常被收敛在关闭路径内。
`container.close()` 在线程池里先以 `wait=True` 关闭线程池、等在途召回收敛，再释放向量资源（顺序颠倒会静默摘掉语义召回那一路），不留悬挂资源；reload 遗留的旧容器
延迟关闭任务也会在退出前收敛。知识库内容热更新由自动轮询完成（也可手动
`POST /api/admin/reload`），无需重启进程。

**请求进入编排后**：

1. 废弃话术能力（`abilityCode=0`）直接返回空 `answer` 的成功响应，`route_key=script`；
2. `abilityCode=2` 走 `await asyncio.to_thread(container.article.search, ...)`（索引检索不占事件循环）；
3. `abilityCode=1` 走 `await container.assistant.search(question, phonenum)`，内部按顺序
   命中即返回：手机号抽取与剥离 → 纯手机号 → class7 规则 → class1 精准规则 →
   名称库精确匹配（恰好唯一命中）→ 缴费/充值意图（写 `other.money`，固定展位
   `445985697623441408`）→ 多路召回 + 重排序（线程池，避免阻塞事件循环）→ 兜底；
4. `finally`：整段包在异常防护里，旁路统计（`call_stat.record_http()` + 按 `route_key`
   记分业务量）、旁路采集（仅内存 append）任一失败只记日志，绝不覆盖正常 `return`；
   最后记录请求耗时日志。

匹配顺序、金额抽取、URL `id` 解析、倒排索引分隔符、三路召回阈值与重排序逻辑
与原始实现保持一致；清洗规则默认用清洗后文本判定（`RULE_MATCH_CLEANED_TEXT=1`），
由根 `.env` 的 `RULE_MATCH_CLEANED_TEXT=0` 可回退到「关键词清洗、原文判定」
行为用于回归对比。

---

## 7. 部署

```bash
python -m pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt
python tests/selfcheck.py               # 离线自检，不启服务
python main.py                          # 在线侧：启动同步自动灌库，之后每 30s 轮询 Excel
python -m knowledge --check            # 可选：只读校验水位、列声明、同批次与源文件哈希
python -m knowledge                    # 可选：手动强制全量重灌（轮询也会自动触发）
python tests/smoke_chat_agent.py        # 在线冒烟
python -m req_log --check               # 只读列出按天表与过期表
./run.sh                                # 按 WGT_PORT 生成 -p 映射启动容器（镜像需先手动构建/导入）
```

非容器环境安装必须带上 CPU 索引，否则 `constraints.txt` 锁的 `torch==2.16.0+cpu` 无源可满足；
容器构建时 `Dockerfile` 已带同一参数。上述 `pip install` 建议在干净 venv / 镜像内执行：宿主机若预装 `opentelemetry-sdk 1.43.0`，
会与 `constraints.txt` 锁定的 `opentelemetry-api 1.46.2`（`fastapi 0.169.1` 要求 `>=1.44.0`）冲突；
`python:3.12-slim` 基础镜像不含 sdk，镜像构建不受影响。

`Dockerfile` 固化 `TZ=Asia/Shanghai`；`docker-entrypoint.sh` 在 `exec` 在线进程前
检查知识库，首次启动或水位 / 列声明 / 源文件哈希校验未通过时打印失败原因再执行
`python -m knowledge` 全量重灌，校验通过时也保留水位与数据质量告警到启动日志；
镜像的重建与导入由部署侧手动完成（`docker build -t aiassistantwgt-v3 .` 或镜像导入），
`run.sh` 不构建镜像、也不提供重建开关，只在镜像缺失时 fail-fast 提示；改端口 / 改配置 / 改 Excel 都不需要重建镜像。
`run.sh` 从根 `.env` 读端口生成 `-p` 映射，仅保留 `--cpus=2` CPU 边界、不设 `--memory` 上限（语义模型常驻内存），把 4 个可写 runtime / 日志卷
逐一纳入单实例检测，另把宿主机根 `.env`、`knowledge/xlsx` 与 `matchers/models` 以只读方式
挂到容器内对应路径（`.dockerignore` 排除 `.env` 与模型目录：前者避免镜像内配置与宿主错配，
后者避免镜像膨胀；模型缺失时语义召回降级并告警，视作部署不完整）；
重建容器前先按 `src/timing.py::DOCKER_STOP_GRACE_SEC` 优雅停止，给 lifespan 的
shutdown / atexit 留出刷净统计与采集尾部缓冲的窗口（SIGKILL 会跳过这段）。
`lifespan` 的 finally 把两个旁路、旧容器延迟关闭任务、当前容器关闭拆成逐段
`wait_for` / `asyncio.wait` 有界等待，任一段卡住只记日志并继续下一段，关闭链上界
`SHUTDOWN_TOTAL_TIMEOUT_SEC` 严格小于停止窗口；数值关系由 `src/timing.py` 的 assert
与 `tests/static/check_structure.py::check_shutdown_bounds` 共同锁定。
带参数的一次性任务只允许三条只读命令（`python -m knowledge --check` /
`python -m req_log --check` / `python tests/selfcheck.py`）：不映射宿主端口，4 个 runtime /
日志卷全部改挂只读并置 `WGT_READONLY_TASK=1` 让入口跳过检查/重灌，可安全地与常驻容器并存，
不会并发写同一个 db；其它命令（含强制重灌）一律以退出码 2 拒绝。镜像 `HEALTHCHECK` 动态解析
`WGT_PORT` 打 `GET /health`，改端口不需要重建镜像规则。
改端口只改根 `.env` 一行，重跑 `./run.sh` 后生效；`docker restart` 不重算 `-p` 映射。
改完 Excel：**无需任何手工操作**。xlsx 由只读卷提供，在线进程轮询比对 `source_hash`，
检测到变更即全量重灌 + 自动热重载索引（重载只承接熔断保护态，召回缓存随新容器重建，
不会复用旧知识库的召回结果）；下次容器启动时入口校验与启动同步也会各做一次幂等检查。
轮询间隔是 `knowledge/sync.py` 的 `POLL_INTERVAL_SEC`（默认 30s，设为 <= 0 只保留启动同步），
调整它不新增根 `.env` 键，不打破 19 键键表。想不等轮询立即生效可手动
`POST /api/admin/reload`；容器与非容器部署一致，都不要求重启在线进程（在线侧不缓存 Excel）。
代码或依赖有变更时由部署侧手动重建/导入镜像，再重跑 `./run.sh` 重建容器。
语义模型与向量矩阵常驻内存，`run.sh` 不设 `--memory` 上限、仅保留 `--cpus=2`；硬内存上限会触发 OOMKill。

自检已拆成三层：`tests/unit/test_*.py` 是 pytest 风格单测（`pytest.ini` 声明 testpaths，
可选 `python -m pip install -r requirements-dev.txt` 后直接 `pytest tests/unit`），覆盖配置语法与唯一来源、端口 fail-fast、19 键模板同步、DTO / 响应构造、
清洗与 15 条金额表驱动用例、规则匹配、知识库落库与只读、列漂移 / 原子回滚 / 源文件哈希、
知识库自动同步（无变更不写库 / Excel 变更自动重灌 / 缺库与批次漂移自愈）、
AI 助手八步编排、宣发索引语义等价、召回缓存与熔断、统计与采集旁路；
`tests/static/check_structure.py` 是结构不变量静态检查（`python -m tests.static.check_structure`），
做 AST 结构断言、文本约束、隔离子进程行为断言与部署脚本校验，含降级状态机、包根零重依赖、
路由 key 单一来源、导出表与生产消费点一致、配置分发（`.env` 只读卷 + `.dockerignore` 排除）、
一次性只读任务白名单、时序关系 / 单一来源 / 两层背压 / 只读查询 / 诊断入口标注、
自动同步与共用热重载路径、批次校验单一来源；
`tests/static/check_requirements.py` 单独放需求锁定（已移除的导出侧、不内置 CI、CPU torch 锁、
单实例文档措辞）；`tests/selfcheck.py` 做依赖前置探测 + 自动发现单测模块 + 收集两类静态检查
的聚合 runner。
行数断言仍由 xlsx 实际数据动态推导，临时产物落在 `tempfile`，不污染各包 `runtime/`。
仓库不内置 CI 工作流：离线自检由 `python tests/selfcheck.py` 在本地或外部流水线中执行，
装依赖 → 跑自检 → 启动服务（启动同步自动灌库，`--check` 仅作可选只读复核）由部署侧自行编排。

---

## 8. 刻意不做 / 已知限制

- **不提供每日 AVL 导出侧**：需求变更后不再有独立导出进程、cron 触发、文件名产物与
  导出前刷盘端点；请求采集库只供在线侧写入与 `--check` 只读自检，不对接任何外部上游。
- **跨进程缓冲不做共享存储**：`req_log` 缓冲只在在线进程内，由后台线程落库；
  关闭时经 lifespan / atexit 刷净，不做跨实例聚合。
- **不引入生成式问答、不改对外字段形状**：`content.other` 仍是对象 / JSON 字符串 /
  `None` 三种形态并存，这是历史契约，消费端需按 `class` 分支解析。
- **语义召回必需**：依赖随 `requirements.txt` 安装、模型目录由部署侧挂载；任一缺失时召回质量会下降
  （只剩分词 + rapidfuzz 模糊字符串 + `SequenceMatcher` 重排），启动日志与 `summary()` 会标明
  `semantic_available: false`，应视作部署不完整并补齐后再上线。
- **线程池受 GIL 限制**：16 线程 `ThreadPoolExecutor` 只避免阻塞事件循环，无法多核并行；
  宣发检索改走 `asyncio.to_thread`，召回前有有界 LRU 缓存（`RECALL_CACHE_SIZE`，默认 512）
  与熔断器（连续 `RECALL_BREAKER_FAILURES` 次超时后冷却 `RECALL_BREAKER_COOLDOWN_SEC` 秒，
  冷却期内直接快速失败、不再提交线程池，半开只放行一个探测）。背压分两层：
  `asyncio.Semaphore` 对「排队 + 执行」的协程数做有界并发（默认等于
  `EXECUTOR_MAX_WORKERS`，最小 4），另按线程池**真实未完成任务数**（`summary()` 的
  `recall_inflight`）挡住新提交——超时协程会释放信号量，其线程任务却仍在跑，单靠信号量
  会低估占用。提交改为 `executor.submit` + `asyncio.wrap_future`，2s 超时把 cancel 传播到
  底层 Future，排队中未启动的任务能被真正摘出线程池队列；已在执行的任务仍受 GIL /
  不可强杀约束，由熔断与背压兜住。热重载只承接熔断状态、不迁移 LRU 缓存：缓存键
  `(rest, top_k)` 不含知识库版本，迁移会让换库后的新容器静默返回旧知识库算出的规则 ID；
  熔断态本身也不承接半开探测标志，否则新容器没有任何在途任务去清标志，冷却后会永久
  拒绝放行（回归用例已锁定）。
- **时序常量集中在 `src/timing.py`**：召回超时 2s → 旧容器释放宽限 5s → 重载最小间隔
  10s → 轮询 30s，以及两个旁路的刷盘 / 清理 / 日志节流间隔，数值只在该模块声明，
  模块级 `assert` 与静态检查共同锁定大小关系，不再靠注释维系。
- **匹配仍为全库线性扫描**：`VectorMatcher.exact_match`、分词路、`SequenceMatcher` 重排与
  `RuleMatcher.match` 都随名称库 / 规则数线性增长，当前数据量（1064 条 NAME）下为毫秒级；
  `question` 已限长 1000 字符，`_fuzzy_names` 的 `limit=None` 仍按阈值召回全部候选。
  规模继续扩大需引入倒排 / ANN 索引与独立召回进程；本次改造不改变匹配语义，故未纳入。
- **坐实单实例部署**：uvicorn 单进程、无 workers，也不支持外部多实例 + 负载均衡；
  各实例旁路缓冲独立、`call_stat` / `req_log` 产物不聚合。`run.sh` 逐一检查 4 个可写运行时卷，
  任一被其它运行中容器挂载即拒绝启动；需要扩容时须先改造旁路存储与聚合口径。
  `run.sh` 白名单内的一次性只读任务不在该限制内：全部卷只读、入口跳过重灌，不写任何产物。
- `RuleMatcher` 默认用清洗后文本判定，与原始实现原文判定行为不完全一致；
  `RULE_MATCH_CLEANED_TEXT=0` 可回退。
- 话术能力（`abilityCode=0`）仍已废弃；`label1` / `label2` / `history` 仍未参与匹配。
- 自动同步采用**定时轮询 + 全量重灌**，不是文件事件监听或增量更新：默认 30s 一次，
  改动后最长约一个轮询周期生效；每轮会重读 4 个 xlsx 算 `source_hash`，变更时重建全部
  表与内存索引，没有"只更新变动行"的路径。xlsx 与知识库规模显著变大后需换成
  事件驱动 / 增量导入，当前数据量下开销可忽略。本轮未改动匹配算法与导入方式（线性扫描、
  全量重灌照旧），只修了配置分发、声明冗余、注入口径、自检口径与轮询解耦。
  语义模型与向量矩阵改为**进程级复用**（`matchers/vector_matcher.py` 按「模型目录 +
  名称库内容摘要」缓存）：只要模型与 NAME 未变，热重载重建 `ServiceContainer` 不再加载
  模型 / encode 全量名称库，旧容器 5s 释放窗口内也不再出现第二份模型与向量矩阵；
  缓存为**有界 LRU**（`_SEMANTIC_CACHE_MAX_ENTRIES=2`，覆盖旧容器 5s 释放窗口）：
  `VectorMatcher.close()` 只解除实例引用，名称库内容真的变化时缓存键随之变化，仍会重新
  encode，但最旧一套模型/矩阵由 `_cache_put()` 淘汰并交回 GC，缓存总体积不随 Excel
  变更次数增长。回归用例 `test_semantic_cache_bounded` 锁定该上界。
- **容量水位与扩容触发条件**：当前 4 张表约 `names` 1064 / `articles` 39 /
  `class7_rules` 16 / `class1_rules` 15 行，30s 轮询的 4 次 `COUNT(*)` + 4 个 xlsx 全文件
  sha256 与线性扫描匹配在该量级可忽略。当 `names` 过万、单次 `fuzzy_match` 明显逼近 2s
  召回超时，或 Excel 变更在 10s 重载限频窗口内反复触发时，应先引入倒排 / ANN 与按表级
  hash 的增量导入，再考虑改造旁路存储聚合口径做多实例扩容。
- **自检拆成结构不变量与需求锁定**：`tests/static/check_structure.py` 校验键表 / 分组 /
  导出关系 / 降级状态机 / 时序关系 / 单一来源等可执行约束，不把当前配置取值或检查项数量
  钉成快照；「移除每日 AVL 导出侧」「不内置 CI」「固定 CPU 版 torch」「单实例文档措辞」
  这类需求锁定集中在 `tests/static/check_requirements.py` 并显式标注，换 torch 版本或改
  文档措辞时应评审该模块，而不是被结构自检误报。`python tests/selfcheck.py` 同时收集两者。

---

## 9. 组件与业务层详细契约索引

| 文档 | 内容 |
| --- | --- |
| `knowledge/README.md` | 写入侧边界、registry 声明、原子切换与全局批次、水位表、自动同步（轮询 / 重灌 / 热重载）、运行命令 |
| `services/README.md` | 在线业务层组成、根 `.env` 的 10 个业务键、读写边界、匹配顺序、other 形态 |
| `matchers/README.md` | 算法层模块边界、根 `.env` 的 4 个匹配键、降级矩阵、规则表达式语法 |
| `call_stat/README.md` | 统计口径、根 `.env` 的 2 个统计键、GET 查询契约、生命周期 |
| `req_log/README.md` | 按天分表选型、根 `.env` 的 2 个采集键、只读自检、时区口径 |
| `tests/README.md` | 单测 / 静态检查 / 聚合入口与冒烟脚本用法 |
| `how_to_run.txt` | 运行与自检速查 |
