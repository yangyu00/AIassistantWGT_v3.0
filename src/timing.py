"""全进程时序常量的唯一声明（纯标准库、零 I/O、零第三方依赖）。

召回超时 → 旧容器释放宽限 → 重载最小间隔 → 知识库轮询间隔 是一条有严格
大小关系的链；旁路刷盘、清理与日志节流间隔同理。原先这些数值散落在 5 个模块，
靠注释维系「grace > 召回超时」「reload 间隔 > grace」这类约束，且自检无任何断言
保护，改一处就可能让旧容器在在途召回结束前被释放、或让限频窗口小于释放窗口。

所有数值只在这里声明，各模块以别名引入（保留原模块级名字供自检与用例覆盖）；
本模块的 assert 与 tests/static/check_structure.py::check_timing_invariants 一起
把关系钉成结构不变量，而不是注释约定。
"""

# --- 在线召回与热重载 ---
RECALL_TIMEOUT_SEC = 2.0
OLD_CONTAINER_GRACE_SEC = 5.0
RELOAD_MIN_INTERVAL_SEC = 10.0
POLL_INTERVAL_SEC = 30.0

# --- 调用量统计旁路 ---
CALL_STAT_FLUSH_INTERVAL_SEC = 5.0
CALL_STAT_PRUNE_INTERVAL_SEC = 3600.0
CALL_STAT_RETENTION_DAYS = 365
CALL_STAT_FLUSH_ERROR_LOG_INTERVAL_SEC = 30.0

# --- 请求采集旁路 ---
REQ_LOG_FLUSH_BATCH = 50
REQ_LOG_FLUSH_INTERVAL_SEC = 0.5
REQ_LOG_PURGE_INTERVAL_SEC = 3600.0
REQ_LOG_MAX_PENDING = 10000
REQ_LOG_MAX_BACKOFF_SEC = 10.0
REQ_LOG_DROP_WARN_INTERVAL_SEC = 30.0
REQ_LOG_FLUSH_ERROR_LOG_INTERVAL_SEC = 30.0

# --- 优雅关闭窗口（lifespan finally 每段有界；总和必须小于 docker stop --time）---
# 两个旁路各一段（内部 join(timeout=5) 自行收敛）、旧容器延迟关闭任务一段、
# 当前容器关闭一段。任何一段卡住只记日志并继续下一段，不让 SIGKILL 跳过尾部刷盘。
SHUTDOWN_SIDECAR_TIMEOUT_SEC = 6.0
SHUTDOWN_PENDING_CLOSES_TIMEOUT_SEC = 6.0
SHUTDOWN_CONTAINER_TIMEOUT_SEC = 6.0
SHUTDOWN_TOTAL_TIMEOUT_SEC = 25.0
DOCKER_STOP_GRACE_SEC = 30.0

# 大小关系不变量：改数值时先在这里失败，不等到运行期出现静默降级
assert RECALL_TIMEOUT_SEC < OLD_CONTAINER_GRACE_SEC < RELOAD_MIN_INTERVAL_SEC <= POLL_INTERVAL_SEC
assert REQ_LOG_FLUSH_INTERVAL_SEC < CALL_STAT_FLUSH_INTERVAL_SEC
assert REQ_LOG_MAX_BACKOFF_SEC <= CALL_STAT_FLUSH_ERROR_LOG_INTERVAL_SEC
# 关闭链的上界必须小于容器优雅停止窗口，否则 docker stop 超时转 SIGKILL，
# 统计 5s / 采集 0.5s 的尾部增量会在刷净前被截断。
assert (2 * SHUTDOWN_SIDECAR_TIMEOUT_SEC + SHUTDOWN_PENDING_CLOSES_TIMEOUT_SEC
        + SHUTDOWN_CONTAINER_TIMEOUT_SEC) <= SHUTDOWN_TOTAL_TIMEOUT_SEC
assert SHUTDOWN_TOTAL_TIMEOUT_SEC < DOCKER_STOP_GRACE_SEC
