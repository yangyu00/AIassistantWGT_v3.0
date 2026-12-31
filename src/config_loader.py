"""根 .env 的公共装配逻辑（纯标准库）。

语法解析仍由 src/env_reader.py 负责；本模块只统一
「缺文件告警 → 默认值合并 → 数值区间校验/回落」这段模板。
唯一键表、默认值与分组返回结构由 app_config.load_settings() 声明。
"""
import sys
from pathlib import Path
from typing import Dict, Tuple

from src.env_reader import read_env_file


def warn(label: str, msg: str) -> None:
    print(f"[{label}] 警告：{msg}", file=sys.stderr)


def merge_env(path: Path, defaults: Dict[str, str], label: str) -> Tuple[Dict[str, str], bool]:
    """读 .env 并与内置默认值合并；返回 (配置字典, 文件是否存在)。"""
    raw, existed = read_env_file(path)
    if not existed:
        warn(label, f"缺 {Path(path).name}，全部回落内置默认值")
    cfg = dict(defaults)
    cfg.update(raw)
    return cfg, existed


def num_in_range(cfg: Dict[str, str], key: str, low: float, high: float,
                 defaults: Dict[str, str], label: str, *, as_int: bool):
    """取数值并做区间校验；非法值告警并回落该项默认值。"""
    fallback = int(defaults[key]) if as_int else float(defaults[key])
    try:
        value = int(cfg[key]) if as_int else float(cfg[key])
        if not (low <= value <= high):
            raise ValueError
        return value
    except (TypeError, ValueError):
        warn(label, f"{key} 非法值 {cfg[key]!r}，回落默认值")
        return fallback


def int_in_range(cfg, key, low, high, defaults, label):
    return num_in_range(cfg, key, low, high, defaults, label, as_int=True)


def float_in_range(cfg, key, low, high, defaults, label):
    return num_in_range(cfg, key, low, high, defaults, label, as_int=False)
