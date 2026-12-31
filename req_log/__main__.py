"""请求采集只读自检入口：python -m req_log --check"""
import argparse
import sys

from req_log.collector import list_expired, list_tables
from app_config import load_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="请求采集按天表只读自检")
    parser.add_argument("--check", action="store_true", help="列出按天表与过期表（只读）")
    args = parser.parse_args()
    if not args.check:
        parser.print_help()
        return 0
    try:
        cfg = load_settings()["req_log"]
        for name in list_tables(cfg["DB_PATH"]):
            print(name)
        expired = list_expired(cfg)
        if expired:
            print(f"过期表 {len(expired)} 张（由在线进程每小时清理）: {', '.join(expired)}")
        return 0
    except Exception as exc:
        print(f"只读自检失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
