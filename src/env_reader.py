"""根 .env 的统一语法解析（纯标准库，零 I/O 副作用）。

只认整行 `#` 注释与 `KEY=VALUE`；
不支持引号、行内注释、`${VAR}` 插值，也不读系统环境变量。
键表、默认值与装配行为由 app_config 声明，本模块只负责语法。
"""
from pathlib import Path
from typing import Dict, Tuple


def read_env_file(path: Path) -> Tuple[Dict[str, str], bool]:
    """返回 (键值字典, 文件是否存在)。缺文件返回 ({}, False)，由调用方决定告警或回落。"""
    cfg: Dict[str, str] = {}
    path = Path(path)
    if not path.is_file():
        return cfg, False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        cfg[key] = value.strip()
    return cfg, True
