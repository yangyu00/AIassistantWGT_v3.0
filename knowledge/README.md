# knowledge/ · 知识库写入侧与自动同步详细契约

## 1. 边界

写入侧逻辑 = `knowledge/loader.py`（`python -m knowledge` 是手动入口）；
在线侧 = `python main.py`（唯一常驻进程），由 `knowledge/sync.py` 在启动同步与轮询任务中
调用同一套 loader 逻辑，不新增常驻进程、不复制写入实现。
在线**业务链路**只读 `knowledge/runtime/knowledge.db`；唯一允许写该文件的是
`knowledge.sync.sync_if_changed()` 调用的 `build_knowledge_db()`，全程在线程池执行。
库路径统一由在线侧 `app_config.load_settings()["services"]["KNOWLEDGE_DB_PATH"]` 传入
（手动入口 `python -m knowledge` 的 `--db` 缺省与自动同步取同一装配结果），代码/配置互不引用。表名清单与列顺序的唯一声明是
`src/schema.py`，`registry.json` 只补充 file / sheet / read_by 输入声明，
`load_registry()` 强制校验两者一致（含表顺序），不一致即 `RegistryError`（退出码 2）。
改列声明只需改 `src/schema.py` 并同步 `knowledge/registry.json`；改库路径看 `app_config.py`。
在线侧 `startup_check()` 会用 `PRAGMA table_info` 校验磁盘库与 schema 的列集合；
写入侧 `verify_knowledge_db()` 用同一口径校验表齐备、列集合、同批次与水位行数，并接收
自定义 `registry` / `xlsx_dir` / `db_path`，供 `--check`、容器入口与自动同步使用。
SQLite 标识符加引号与批次一致性校验分别由 `src/sqlite_util.quote_identifier` /
`assert_same_batch` 提供，两侧共用一份实现。

## 2. 输入

`knowledge/xlsx/` 是唯一输入目录（随仓库提交，容器部署时由只读卷挂入），
文件与表的对应由 `registry.json` 声明：

| 表 | 文件 | Sheet | 列 | 读取方式 |
| --- | --- | --- | --- | --- |
| `articles` | `articles.xlsx` | `Sheet1` | 图片地址, 关键字, 跳转地址, 标题 | 按表头（首行为列名） |
| `class7_rules` | `class7.xlsx` | `Sheet1` | ID, 话术, 停止词 | 按表头 |
| `class1_rules` | `class1.xlsx` | `Sheet1` | ID, 话术, 停止词 | 按表头 |
| `names` | `class1or4.xlsx` | `Sheet1` | ID, NAME | 按表头 |

`registry.json` 损坏（缺键、列重复、表名不合法，或与 `src/schema.py` 的列声明 / 表顺序
不一致）→ 退出码 2；xlsx 缺文件 / 缺 Sheet /
缺列 → fail-fast，当前库不动。ID 一律按字符串读取，避免长整型精度丢失。

## 3. 原子切换与全局批次

每张表先各自一个事务灌 `<table>_stage`，随后用显式 `BEGIN IMMEDIATE` 开启同一个事务：
`_next_batch()` 先算出本轮全局批号 `MAX(batch)+1`，再逐表
`DROP <table>_old` → 当前套 RENAME 为 `<table>_old` → stage RENAME 为当前套 →
`_knowledge_meta` 批次水位与 `source_hash` 推进（所有表写同一个批号），最后 `COMMIT`。
Python sqlite3 的隐式事务不覆盖 DDL，`with conn:` 不能保证回滚，因此必须手动
`BEGIN` / `COMMIT` / `ROLLBACK`；导入失败时当前套不动、整组 DDL 可回滚（有自检注入失败验证）。
磁盘需容纳当前套 + stage 套两份。写入连接默认 `WAL + synchronous=NORMAL`；
文件系统不支持 WAL 时由 `src/sqlite_util.py` 告警回落 DELETE。

`_knowledge_meta`（写入侧维护、在线侧按同名只读）字段：
`table_name / batch / row_count / updated_at / source_hash`，用于在线侧启动自检与人工核对；
在线侧只读取前 4 列，加列不破坏其契约。`source_hash` 是表声明与对应 xlsx 文件内容的
sha256，使内容变更但行数不变也能被检出。全局批号让「四表同批次」成为写入侧保证的
不变量，某张表批次被人为改坏时下一轮重灌也能自愈。

## 4. 自动同步（默认行为）

`knowledge/sync.py` 是检测 + 重灌的唯一入口，由 `main.py` 在两处调用：

- **启动同步**：lifespan 里 `await asyncio.to_thread(sync_if_changed, db_path)`，
  库缺失 / Excel 已变更 / 列或水位或批次漂移时全量重灌，再装配服务容器，
  因此非容器部署也不再需要手动跑 `python -m knowledge`；
- **运行中轮询**：`_knowledge_poll_loop` 每 `POLL_INTERVAL_SEC`（默认 30s）在线程池调
  `sync_if_changed()`，检测到变更则重灌后走与 `/api/admin/reload` 共用的
  `_reload_container()` 自动重建索引；被 10s 限频或构造失败时 `pending_reload`
  保证下一轮继续重试，不会把「库已更新但索引还旧」的状态留在进程里。检测与重建解耦：
  每轮都调 `sync_if_changed()` 比对 `source_hash`，reload 连续失败不会饿死后续 Excel 变更。

`POLL_INTERVAL_SEC` 是模块常量（与旁路刷盘 / 清理间隔同惯例，不新增根 `.env` 键，
保持 19 键键表锁定）；设为 `<= 0` 时只保留启动同步。库有效时一轮只做只读校验与
4 个 xlsx 的哈希，不写库；重灌前先由 `_assert_sources_ready()` 确认 4 个源文件都在，
源文件缺失时直接向上抛错由轮询下一轮重试，避免「每轮校验失败 → 重灌失败」的循环掩盖
真实原因；重灌完成后还会只读扫描 `articles` 的重复关键字并节流告警。
运行中重灌与在线只读之间由双套表原子切换保证，当前套始终可读；在线侧
`services/reader.load_snapshot()` 以单连接只读事务取四表同批次快照，一次装配不会跨批次。

## 5. 手动命令

```bash
python -m knowledge                 # 强制全量重灌（正常由自动同步完成）
python -m knowledge --check         # 只读校验水位、列声明、同批次与源文件哈希
python -m knowledge --db /path/knowledge.db --xlsx-dir /path/xlsx
python -m knowledge --registry /path/registry.json   # 指定表声明文件（--check 同样生效；须与 src/schema.py 一致）
curl -X POST http://127.0.0.1:<WGT_PORT>/api/admin/reload   # 不等轮询、立即热重载索引
```

`--check` 返回非 0 即需重灌；容器入口据此打印失败原因并自动执行全量重灌，
与在线进程启动同步构成幂等双保险。`--check` 与灌库完成后还会只读扫描 `articles` 的
重复关键字，超过 `CONFLICT_WARN_THRESHOLD`（默认 0，即任何冲突都告警）时向 stderr 输出
告警；只做诊断不阻断重灌，避免历史数据里的存量冲突卡死服务启动。
运行时产物落在 `knowledge/runtime/`，被 `.gitignore` 忽略，保留 `.gitkeep`。
