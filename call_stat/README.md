# call_stat/ · 调用量统计详细契约

## 1. 组成与口径

| 模块 | 职责 |
| --- | --- |
| `app_config.py`（根） | 唯一配置装配 `load_settings()["call_stat"]` |
| `business.py` | re-export `src/route_keys.py` 的 `BUSINESS_KEYS`（10 个终点 key 唯一声明） |
| `storage.py` | `call_sum.db` 两张表：`call_sum`（总量）、`call_business_sum`（分业务） |
| `counter.py` | 进程内缓冲计数、阈值置信号/定时/shutdown/atexit 四路刷盘（落库只在后台线程）、失败放回缓冲、query 校验与降级 |

`call_sum.db` 表结构（可直接照写）：`call_sum(date TEXT PRIMARY KEY, call_count INTEGER NOT NULL DEFAULT 0)`；
`call_business_sum(date TEXT NOT NULL, business TEXT NOT NULL, call_count INTEGER NOT NULL DEFAULT 0,
PRIMARY KEY(date, business))`。两表按天计，增量以 `INSERT ... ON CONFLICT DO UPDATE` 累加。

**两个口径分母不同**：`callCount` 是 HTTP 访问次数（含 `GET /api/callStat` 自身）；
`byBusiness` 合计是主链路命中次数。本工程一次请求只有一个 question、只命中一个终点，
故「总量 +1、分业务 +1」。GET 自身计入总量但计数在 finally 阶段，本次返回不含本次请求，
且不产生分业务计数。

## 2. 配置键（根 .env 的统计组，2 键）

`CALL_STAT_FLUSH_THRESHOLD`（100）、`CALL_STAT_DB_FILENAME`（call_sum.db）。
全部写在项目根唯一 `.env` 里，键模板见根 `.env.example`，装配统一走
`app_config.load_settings()`（缺文件告警 / 非法值回落由 `src/config_loader.py` 提供）、默认值声明在
`app_config.DEFAULTS`；缺文件告警、缺键静默回落，仅显式非法值告警。
分业务 key 不新增配置键：唯一声明在 `src/route_keys.py::RouteKey`，`business.py` 与
`services/routing.py` 只做 re-export，`tests/selfcheck.py` 校验一致并禁止业务代码里的裸字面量。

## 3. 查询契约（GET /api/callStat）

参数 `date=YYYY-MM-DD` 或 `month=YYYY-MM`，必须且只能提供一个；
可选 `business=<key>` 只筛某一业务。格式非法返回 `code=1`。

- 单日：`{"date":"2026-11-16","callCount":123,"byBusiness":{...补 0...}}`
- 整月：`{"month":"2026-11","days":[{"date":"2026-11-01",...}, ...]}`（补齐整月）
- 传 business：`callCount` 只给该业务量，响应带 `business` 回显

成功时外层统一为 `{"code":0,"msg":"success","result":<上述对象>}`；查询内部异常收敛为
`{"code":1,"msg":"统计查询失败","result":null}`，同步 flush / 查询在线程池内完成，不占事件循环。

## 4. 生命周期

`startup()` 建表、打印当天已落库基数，并启动 5s 定时刷盘线程；增量缓冲达阈值仅置信号
唤醒该线程，请求线程不连库。旁路启动异常由 `main.py` 单独收敛并调 `disable()` 永久降级：`record_*` 直接返回、
`query_stat` 抛错由接口收敛为统计形状，避免没有刷盘线程时增量永久滞留内存；不影响在线服务。
`shutdown()` 在 lifespan 的 finally 里补齐尾部增量并停线程（uvicorn 的 SIGTERM 退出路径不
经过 atexit，故另注册 atexit 兜底）。`startup()` 必须显式传入 `settings["call_stat"]`，
未 startup 时 `get_counter()` 直接报错，不再隐式构造无刷盘线程的计数器。落库失败把增量
放回**有界**缓冲（`_MAX_BUFFERED_INCREMENTS=10000`，与采集侧 `_MAX_PENDING` 同量级，
超限丢弃并节流告警），告警每 30s 节流，`record_*` 只置刷盘信号、由 `safe_flush()` 收敛落库异常，主链路 `finally` 再做
一层防护。整月查询在单条连接内完成。
同一刷盘线程每小时执行一次 `StatStorage.prune(365)`，删除 365 天前的按天行，
两张表不会长期无界增长；保留天数写在 `counter.py` 常量里，不进 `.env`（不改 19 键键表）。
运行时产物落在 `call_stat/runtime/`，被 `.gitignore` 忽略。
