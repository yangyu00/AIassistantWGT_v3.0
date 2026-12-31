# req_log/ · 请求采集详细契约

## 1. 选型

每天新建一张 `req_log_YYYYMMDD` 表（最多 30 天），
而不是单表 + 日期索引。便于按数据日整体查询、过期直接 DROP 表。
在线进程把采集先放内存队列，由后台线程批量写 `req_log/runtime/req_log.db`；
`record_request` 不读 `.env`、不连 SQLite、不占事件循环；缓冲达 50 条只置信号，由后台线程
立即落库，定时 0.5s 兜底。缓冲有界（`_MAX_PENDING=10000`）：落库持续失败时后台线程按
指数退避重试（上限 10s，连续失败期间改用 `_stop.wait()` 严格退避，不被达批次信号绕过）、
失败 ERROR 日志每 30s 节流、回放批次超限时丢弃并每 30s 节流告警，内存与错误日志不会随故障
时长单调膨胀；采集失败保留缓冲行并节流记日志；旁路启动失败由 `disable()`
永久降级，主链路完全不做 I/O（`record_request` 直接返回，不再走离线退化分支连库）。

字段固定 5 列：`op_time, req_time, user_id, question, route_key`，列均为 TEXT。
按天表名由 `table_name()` 以 `req_log_` 加 8 位数据日生成，过期表由 `list_expired()`
只读计算、在线侧 `purge_expired()` 执行 DROP；SQLite 标识符统一走
`src.sqlite_util.quote_identifier`。
本工程一次请求只有一个 question、一个命中终点，故一次请求写 1 行。

## 2. 配置键（根 .env 的采集组，2 键）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `REQ_LOG_DB_FILENAME` | `req_log.db` | 采集库 |
| `REQ_LOG_RETENTION_DAYS` | `30` | 按天表保留天数 |

全部写在项目根唯一 `.env` 里，由 `app_config.load_settings()["req_log"]` 装配；
缺文件告警、缺键静默回落，仅显式非法值告警。与 `call_stat` 同口径：配置只由
`main.py` / 自检入口显式下发，`collector.py` 不 import `app_config`、不在函数内隐式回读
`.env`（只读自检入口 `req_log/__main__.py` 例外，需 `load_settings()` 取库路径），
缺 config 由 `_require_config()` 直接报错。按需求变更已移除每日 AVL 导出侧，
故不配置导出目录、文件名前缀、空文件开关与 SFTP 回传，也不引入跨包配置引用。

## 3. 只读自检

`python -m req_log --check` 只读列出按天表与过期表，不执行 DROP。
`read_day()` 供自检 / 小数据量调用，需显式传 `settings["req_log"]`，读取前先 flush
本进程缓冲，用 `mode=ro` 打开采集库；
仅在「表不存在」（或库文件不存在）时视为该日无数据，库损坏会暴露而不是静默返回空。
过期表除 `startup()` 外，在线进程内每小时清理一次，不再只依赖外部 cron。

## 4. 时区口径

按天分表、过期清理、在线日志按天轮转都取进程本地时间；容器镜像固化
`TZ=Asia/Shanghai`。若部署环境 TZ 改掉，需保证容器内本地时区与数据日口径一致，
否则跨天采集切分与日志切分会偏移。
