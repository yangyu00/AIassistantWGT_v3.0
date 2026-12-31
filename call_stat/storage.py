"""统计落库：call_sum（HTTP 访问总量）+ call_business_sum（分业务命中量）。

两张表按天计，增量缓冲达阈值才落库（由 counter.py 控制）。
"""
import calendar
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Optional, Tuple


class StatStorage:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        """写连接：只在建表 / 增量落库 / 清理时使用，PRAGMA 每条连接只配一次。"""
        from src.sqlite_util import configure_connection  # 入口函数内延迟加载

        conn = sqlite3.connect(str(self.db_path))
        configure_connection(conn)
        return conn

    def _connect_ro(self) -> sqlite3.Connection:
        """纯查询用 mode=ro：不建库、不执行 journal_mode=WAL 这类写 PRAGMA。"""
        return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)

    def startup(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS call_sum ("
                             "date TEXT PRIMARY KEY, call_count INTEGER NOT NULL DEFAULT 0)")
                conn.execute("CREATE TABLE IF NOT EXISTS call_business_sum ("
                             "date TEXT NOT NULL, business TEXT NOT NULL, call_count INTEGER NOT NULL DEFAULT 0, "
                             "PRIMARY KEY(date, business))")
        finally:
            conn.close()

    def apply_delta(self, total: Dict[str, int], business: Dict[Tuple[str, str], int]) -> None:
        if not total and not business:
            return
        conn = self._connect()
        try:
            with conn:
                for day, count in total.items():
                    conn.execute(
                        "INSERT INTO call_sum(date, call_count) VALUES (?, ?) "
                        "ON CONFLICT(date) DO UPDATE SET call_count=call_count+excluded.call_count",
                        (day, count),
                    )
                for (day, key), count in business.items():
                    conn.execute(
                        "INSERT INTO call_business_sum(date, business, call_count) VALUES (?, ?, ?) "
                        "ON CONFLICT(date, business) DO UPDATE SET call_count=call_count+excluded.call_count",
                        (day, key, count),
                    )
        finally:
            conn.close()

    @staticmethod
    def _read_day_on(conn: sqlite3.Connection, day: str) -> Tuple[int, Dict[str, int]]:
        total = conn.execute("SELECT call_count FROM call_sum WHERE date=?", (day,)).fetchone()
        by_business = dict(conn.execute(
            "SELECT business, call_count FROM call_business_sum WHERE date=?", (day,)
        ).fetchall())
        return (int(total[0]) if total else 0), by_business

    def read_day(self, day: str) -> Tuple[int, Dict[str, int]]:
        conn = self._connect()
        try:
            return self._read_day_on(conn, day)
        finally:
            conn.close()

    def prune(self, retention_days: int) -> int:
        """删除超过保留天数的按天统计行，返回删除行数；仅在线进程后台线程调用。"""
        cutoff = (date.today() - timedelta(days=retention_days)).isoformat()
        conn = self._connect()
        try:
            with conn:
                total = conn.execute("DELETE FROM call_sum WHERE date < ?", (cutoff,)).rowcount
                business = conn.execute(
                    "DELETE FROM call_business_sum WHERE date < ?", (cutoff,)).rowcount
            return (total or 0) + (business or 0)
        finally:
            conn.close()

    def query(self, *, day: str = None, month: str = None, business: str = None) -> dict:
        """返回统计对象；day/month 由 counter 校验后传入。

        整月查询在单条连接内完成，避免 N 天 × (连接 + 2 条 PRAGMA) 的开销。
        """
        from call_stat.business import BUSINESS_KEYS

        conn = self._connect_ro()
        try:
            def shape(day_str: str) -> dict:
                total, by_business = self._read_day_on(conn, day_str)
                if business is not None:
                    return {"date": day_str, "callCount": by_business.get(business, 0),
                            "business": business}
                return {"date": day_str, "callCount": total,
                        "byBusiness": {k: by_business.get(k, 0) for k in BUSINESS_KEYS}}

            if day is not None:
                return shape(day)
            year, mon = int(month[:4]), int(month[5:7])
            days = [f"{year:04d}-{mon:02d}-{d:02d}"
                    for d in range(1, calendar.monthrange(year, mon)[1] + 1)]
            result = {"month": month, "days": [shape(d) for d in days]}
            if business is not None:
                result["business"] = business
            return result
        finally:
            conn.close()
