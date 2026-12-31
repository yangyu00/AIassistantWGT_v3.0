# services/ · 在线业务层详细契约

## 1. 组成

| 模块 | 职责 |
| --- | --- |
| `app_config.py`（根） | 唯一配置装配 `load_settings()["services"]`，10 个业务键由 `ServiceContainer` 注入 |
| `reader.py` | 只读 knowledge.db（mode=ro），表名/列序/水位表取自 `src/schema.py`（与写入侧同源），校验列漂移与四表同批次；`load_snapshot()` 单连接只读事务一次装配 |
| `container.py` | `ServiceContainer.startup()` 一次性装配索引、匹配器、线程池；`close()` 释放 |
| `routing.py` | re-export `src/route_keys.py` 的 `RouteKey` / `BUSINESS_KEYS` / `ROUTE_KEYS`，并声明 `RouteHit` |
| `intent.py` | 缴费/充值意图判定 |
| `article_service.py` | 宣发关键字倒排索引与检索；重复关键字保留首条并记入 `conflicts` 告警 |
| `assistant_service.py` | AI 助手八步匹配流程编排 |
| `response_builder.py` | 全站统一响应构造 |

包根为空包，调用方直接 import services.<子模块>，不再维护无消费点的转发导出层。
知识库热重载由 `main.py` 的 `_reload_container()` 重新调用
`ServiceContainer.startup(settings["services"], settings["matchers"])` 后整体替换容器实现；
手动端点 `/api/admin/reload` 与 `knowledge.sync` 的自动轮询共用这一条路径（同一把
`reload_lock`，轮询被限频时下一轮自动重试），两次重载至少间隔 10s
（大于旧容器 5s 释放窗口），替换前由
`AssistantService.adopt_protection_state()` 只承接熔断状态；召回 LRU 缓存的键不含知识库
版本，必须随新容器重建，否则换库后会静默复用旧库结果。
`summary()` 额外暴露 `recall_degraded_requests` 用于观测降级。`close()` 在线程池里先以
`wait=True` 关闭线程池等在途召回收敛，再释放向量资源。本层不缓存 Excel、也不自行感知 db 变更。

## 2. 配置键（根 .env 的在线业务组，10 键）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `KNOWLEDGE_DB_ROOT` | `knowledge/runtime` | 按项目根锚定 |
| `KNOWLEDGE_DB_FILENAME` | `knowledge.db` | 只读库文件名 |
| `RECHARGE_SLOT_ID` | `445985697623441408` | 缴费固定展位 |
| `FUZZY_TOP_K` | `10` | 重排序取前 N |
| `EXECUTOR_MAX_WORKERS` | `16` | 模糊匹配线程池 |
| `RULE_MATCH_CLEANED_TEXT` | `1` | `0` 回退原始实现原文判定 |
| `ARTICLE_PHONENUM_IN_OTHER` | `1` | 宣发 other 追加 phoneNumber |
| `RECALL_CACHE_SIZE` | `512` | 召回结果 LRU 缓存条数（0 关闭） |
| `RECALL_BREAKER_FAILURES` | `3` | 连续超时/失败后打开熔断的次数 |
| `RECALL_BREAKER_COOLDOWN_SEC` | `5.0` | 熔断冷却秒数，冷却后只放行一个探测 |

全部写在项目根唯一 `.env` 里，默认值声明在 `app_config.DEFAULTS`，由
`app_config.load_settings()["services"]` 一次装配后传给 `ServiceContainer`；键模板见根
`.env.example`。缺文件告警、缺键静默回落，仅显式非法值告警并回落该项；`FUZZY_TOP_K`
上限 1000、`EXECUTOR_MAX_WORKERS` 上限 128，避免误配撑爆线程池。业务层不再维护
`config.get(..., 默认值)` 第二份回落，缺键直接暴露装配错误。

## 3. 读写边界

**本层**只读 `knowledge.db`，不写业务库；全进程唯一例外是 `knowledge.sync` 调用的
`knowledge.loader` 全量重灌（启动同步 / 轮询，均在线程池），本层不参与、也不感知它。
在线进程允许写的其它产物只有旁路
`call_stat/runtime/call_sum.db`、`req_log/runtime/req_log.db` 与 `log/INFO_*.log`、
`log/ERROR_*.log`。`reader._startup_check_on()` 在启动阶段校验表齐备、`PRAGMA table_info` 列集合、
`_knowledge_meta` 水位行数与四表 `batch` 同批次（缺列 / 多列 / 批次漂移均拒绝），任一项失败
直接抛异常让服务 fail-fast，不带病启动；在线装配走 `reader.load_snapshot()`，单 `mode=ro`
连接 + `BEGIN` 只读事务保证自检与四张表读取共享同一份快照。

## 4. 匹配顺序（abilityCode=1）

手机号抽取 → 纯手机号 → class7 → class1 → 名称库精确 → 缴费意图 →
三路召回 + 重排序（线程池；有界 LRU 缓存 → 熔断判定 → 信号量有界并发 + 2s 超时，超时/失败由熔断器记账并快速失败） → 兜底；命中即返回，每步绑定一个 `RouteKey` 终点 key（唯一声明在 `src/route_keys.py`），
由 `main.py` 交给 `call_stat` 计分业务量。

## 5. other 形态

- AI 助手：`OtherInfo` 对象 `{phoneNumber, money}`（兜底为 `None`）
- 宣发命中：JSON 字符串 `{imagelink, jumplink, title[, phoneNumber]}`
- 宣发兜底 / 异常：`None`

`main.py` 不再对宣发 other 做 `in` 判断，也不整体替换；
响应字段形状与原始实现一致。
