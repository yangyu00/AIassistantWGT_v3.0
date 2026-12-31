"""全项目唯一配置装配：唯一来源是项目根 .env。

原先 5 组 .env（根 + 4 个包）各配一份 config.py，键表、默认值与区间校验分散在
5 个模块里，加一个键要同步代码默认值、实际配置、模板与 4 张文档键表。现统一为：
- 语法解析：src/env_reader.py
- 通用装配（缺文件告警 / 默认值合并 / 数值区间校验）：src/config_loader.py
- 唯一键表、唯一默认值、唯一装配出口：本模块 load_settings()

load_settings() 按作用域分组返回 5 组 dict，各调用方只消费自己那一组；
根 .env 在进程内只解析一次并缓存（端口校验、启动装配、各模块回落装配共享同一份），
运行中改 .env 不影响已启动进程。
resolve_port() 保留为 run.sh / Dockerfile HEALTHCHECK 共用的端口入口。
"""
from pathlib import Path
from typing import Dict

from src.config_loader import float_in_range, int_in_range, merge_env

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DEFAULT_PORT = 7878
PORT_KEY = "WGT_PORT"
LABEL = "app_config"

# 19 个键的唯一默认值声明；.env.example 是同一键表的带注释模板
DEFAULTS: Dict[str, str] = {
    # --- 在线服务端口 ---
    "WGT_PORT": str(DEFAULT_PORT),
    # --- 匹配器 ---
    "VECTOR_MODEL_DIR": "models/paraphrase-multilingual-MiniLM-L12-v2",
    "VECTOR_ENABLED": "1",
    "VECTOR_SIMILARITY_THRESHOLD": "0.7",
    "FUZZY_SCORE_THRESHOLD": "40",
    # --- 在线业务层 ---
    "KNOWLEDGE_DB_ROOT": "knowledge/runtime",
    "KNOWLEDGE_DB_FILENAME": "knowledge.db",
    "RECHARGE_SLOT_ID": "445985697623441408",
    "FUZZY_TOP_K": "10",
    "EXECUTOR_MAX_WORKERS": "16",
    "RULE_MATCH_CLEANED_TEXT": "1",
    "ARTICLE_PHONENUM_IN_OTHER": "1",
    "RECALL_CACHE_SIZE": "512",
    "RECALL_BREAKER_FAILURES": "3",
    "RECALL_BREAKER_COOLDOWN_SEC": "5.0",
    # --- 调用量统计 ---
    "CALL_STAT_FLUSH_THRESHOLD": "100",
    "CALL_STAT_DB_FILENAME": "call_sum.db",
    # --- 请求采集 ---
    "REQ_LOG_DB_FILENAME": "req_log.db",
    "REQ_LOG_RETENTION_DAYS": "30",
}


_ENV_CACHE: Dict[str, str] = {}


def load_env(path: Path = None) -> Dict[str, str]:
    """返回根 .env 与内置默认值合并后的原始键值（值为字符串，不做类型解释）。

    默认路径（项目根 .env）在进程内只解析一次并缓存；显式传 path 时每次读盘，
    供 resolve_port(path) 与自检的临时 .env 使用。始终返回副本，调用方改不到缓存。
    """
    global _ENV_CACHE
    use_cache = path is None or Path(path).resolve() == ENV_PATH.resolve()
    if use_cache and _ENV_CACHE:
        return dict(_ENV_CACHE)
    cfg, _ = merge_env(path or ENV_PATH, DEFAULTS, LABEL)
    if use_cache:
        _ENV_CACHE = dict(cfg)
    return dict(cfg)


def _port_from(cfg: Dict[str, str]) -> int:
    """从已装配的键值里解析端口（纯函数，不读盘）。"""
    raw = cfg.get(PORT_KEY)
    if raw is None or raw == "":
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"{PORT_KEY} 必须是 1~65535 的整数，实际为 {raw!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"{PORT_KEY} 必须是 1~65535 的整数，实际为 {raw!r}")
    return port


def resolve_port(path: Path = None) -> int:
    """端口显式非法值 fail-fast；缺文件/缺键回落 7878。独立进程入口用。"""
    return _port_from(load_env(path))


def _path(raw: str, *, anchor: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else anchor / p


def load_settings(path: Path = None) -> Dict[str, dict]:
    """唯一装配出口：读一次根 .env，按作用域返回 5 组已解释类型的配置。"""
    cfg = load_env(path)

    matchers_dir = BASE_DIR / "matchers"
    call_stat_dir = BASE_DIR / "call_stat"
    req_log_dir = BASE_DIR / "req_log"

    return {
        "app": {"PORT": _port_from(cfg)},
        "matchers": {
            "VECTOR_ENABLED": str(cfg["VECTOR_ENABLED"]).strip() == "1",
            "VECTOR_MODEL_PATH": _path(cfg["VECTOR_MODEL_DIR"], anchor=matchers_dir),
            "VECTOR_SIMILARITY_THRESHOLD": float_in_range(
                cfg, "VECTOR_SIMILARITY_THRESHOLD", 0.0, 1.0, DEFAULTS, LABEL),
            "FUZZY_SCORE_THRESHOLD": float_in_range(
                cfg, "FUZZY_SCORE_THRESHOLD", 0.0, 100.0, DEFAULTS, LABEL),
        },
        "services": {
            "KNOWLEDGE_DB_PATH": _path(cfg["KNOWLEDGE_DB_ROOT"], anchor=BASE_DIR)
            / cfg["KNOWLEDGE_DB_FILENAME"],
            "RECHARGE_SLOT_ID": cfg["RECHARGE_SLOT_ID"],
            "FUZZY_TOP_K": int_in_range(cfg, "FUZZY_TOP_K", 1, 1000, DEFAULTS, LABEL),
            "EXECUTOR_MAX_WORKERS": int_in_range(
                cfg, "EXECUTOR_MAX_WORKERS", 1, 128, DEFAULTS, LABEL),
            "RULE_MATCH_CLEANED_TEXT": str(cfg["RULE_MATCH_CLEANED_TEXT"]).strip() == "1",
            "ARTICLE_PHONENUM_IN_OTHER": str(cfg["ARTICLE_PHONENUM_IN_OTHER"]).strip() == "1",
            "RECALL_CACHE_SIZE": int_in_range(cfg, "RECALL_CACHE_SIZE", 0, 100000, DEFAULTS, LABEL),
            "RECALL_BREAKER_FAILURES": int_in_range(
                cfg, "RECALL_BREAKER_FAILURES", 1, 1000, DEFAULTS, LABEL),
            "RECALL_BREAKER_COOLDOWN_SEC": float_in_range(
                cfg, "RECALL_BREAKER_COOLDOWN_SEC", 0.1, 3600.0, DEFAULTS, LABEL),
        },
        "call_stat": {
            "FLUSH_THRESHOLD": int_in_range(
                cfg, "CALL_STAT_FLUSH_THRESHOLD", 1, 1000000, DEFAULTS, LABEL),
            "DB_PATH": call_stat_dir / "runtime" / cfg["CALL_STAT_DB_FILENAME"],
        },
        "req_log": {
            "DB_PATH": req_log_dir / "runtime" / cfg["REQ_LOG_DB_FILENAME"],
            "RETENTION_DAYS": int_in_range(
                cfg, "REQ_LOG_RETENTION_DAYS", 1, 3650, DEFAULTS, LABEL),
        },
    }
