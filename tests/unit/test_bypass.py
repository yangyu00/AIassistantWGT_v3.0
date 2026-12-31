"""旁路单元测试：统计口径、失败放回缓冲、采集缓冲化与阈值不占事件循环。"""
import sqlite3
import tempfile
from datetime import date
from pathlib import Path

from tests.unit.helpers import eq


def test_call_stat():
    from app_config import load_settings
    from call_stat.counter import CallCounter
    with tempfile.TemporaryDirectory() as d:
        cfg = dict(load_settings()["call_stat"])
        cfg["DB_PATH"] = Path(d) / "call_sum.db"
        cfg["FLUSH_THRESHOLD"] = 100
        c = CallCounter(cfg)
        c.startup()
        c.record_http()
        c.record_http()
        c.record_business("article_hit")
        day = date.today().isoformat()
        result = c.query(day=day)
        eq(result["callCount"], 2)
        eq(result["byBusiness"]["article_hit"], 1)
        month = c.query(month=day[:7], business="article_hit")
        eq(month["business"], "article_hit")
        assert all("byBusiness" not in x for x in month["days"])
        try:
            c.query()
            raise AssertionError("date/month 缺失未报错")
        except ValueError:
            pass
        c.flush()
        c.shutdown()


def test_call_stat_flush_failure():
    """落库失败时增量放回缓冲，且异常被 safe_flush 收敛，不外溢主链路。"""
    from app_config import load_settings
    from call_stat.counter import CallCounter
    with tempfile.TemporaryDirectory() as d:
        cfg = dict(load_settings()["call_stat"])
        cfg["DB_PATH"] = Path(d) / "call_sum.db"
        cfg["FLUSH_THRESHOLD"] = 100000
        cc = CallCounter(cfg)
        cc.startup()
        orig = cc.storage.apply_delta

        def boom(*a, **kw):
            raise OSError("disk full")

        cc.storage.apply_delta = boom
        cc.record_http()
        cc.record_business("article_hit")
        eq(cc._buffered_count(), 2)
        cc.safe_flush()  # 不抛
        eq(cc._buffered_count(), 2)
        cc.storage.apply_delta = orig
        cc.flush()
        eq(cc._buffered_count(), 0)
        eq(cc.storage.read_day(date.today().isoformat())[0], 1)
        cc.shutdown()


def test_req_log():
    from app_config import load_settings
    from req_log.collector import read_day, record_request, startup
    with tempfile.TemporaryDirectory() as d:
        cfg = dict(load_settings()["req_log"])
        cfg["DB_PATH"] = Path(d) / "req_log.db"
        startup(cfg)
        day = date.today().isoformat()
        record_request(user_id="u1", question="交400话费",
                       route_key="ai_recharge", config=cfg)
        rows = read_day(day, cfg)
        eq(len(rows), 1)
        eq(rows[0]["route_key"], "ai_recharge")
        eq(set(rows[0]), {"op_time", "req_time", "user_id", "question", "route_key"})
        from req_log import collector as c
        c.shutdown()


def test_bypass_buffering():
    """采集旁路：record_request 不连 SQLite，read_day 前自动 flush。"""
    from app_config import load_settings
    from req_log import collector as c
    with tempfile.TemporaryDirectory() as d:
        cfg = dict(load_settings()["req_log"])
        cfg["DB_PATH"] = Path(d) / "req_log.db"
        c.shutdown()
        c.startup(cfg)
        orig, n = sqlite3.connect, [0]

        def counting(*a, **kw):
            n[0] += 1
            return orig(*a, **kw)

        sqlite3.connect = counting
        try:
            for i in range(10):
                c.record_request(question=f"q{i}", config=cfg)
            eq(n[0], 0, "10 次采集不应出现逐请求连库")
            eq(len(c.read_day(date.today().isoformat(), cfg)), 10)
        finally:
            sqlite3.connect = orig
            c.shutdown()


def test_threshold_flush_off_eventloop():
    """行为断言：达阈值只置信号，请求线程不出现 sqlite3.connect。"""
    from app_config import load_settings
    from call_stat.counter import CallCounter
    from req_log import collector as c
    with tempfile.TemporaryDirectory() as d:
        cfg = dict(load_settings()["call_stat"])
        cfg["DB_PATH"] = Path(d) / "call_sum.db"
        cfg["FLUSH_THRESHOLD"] = 1
        cc = CallCounter(cfg)          # 不 startup：没有后台线程，纯看请求侧行为
        cc.storage.startup()           # 只建表，便于收尾时正常落库
        rcfg = dict(load_settings()["req_log"])
        rcfg["DB_PATH"] = Path(d) / "req_log.db"
        buf = c.RequestLogBuffer(rcfg)  # 不 start：同上
        c._BUFFER = buf
        orig, n = sqlite3.connect, [0]

        def counting(*a, **kw):
            n[0] += 1
            return orig(*a, **kw)

        sqlite3.connect = counting
        try:
            cc.record_http()
            assert cc._flush_signal.is_set(), "统计达阈值未置刷盘信号"
            for _ in range(60):
                c.record_request(question="q", config=rcfg)
            assert buf._flush_signal.is_set(), "采集达批次未置刷盘信号"
            eq(n[0], 0, "达阈值时不得在请求线程连库")
        finally:
            sqlite3.connect = orig
            cc.shutdown()
            c.shutdown()


def test_req_log_buffer_bounded():
    """缓冲有界：落库持续失败时 append 不无限堆积，丢弃计数可观测。"""
    from app_config import load_settings
    from req_log import collector as c
    with tempfile.TemporaryDirectory() as d:
        cfg = dict(load_settings()["req_log"])
        cfg["DB_PATH"] = Path(d) / "req_log.db"
        buf = c.RequestLogBuffer(cfg)       # 不 start：只验证 append 的边界行为
        table = c.table_name(date.today().isoformat())
        for i in range(c._MAX_PENDING + 50):
            buf.append(table, ("d", "t", "u", f"q{i}", "k"))
        assert len(buf._pending) <= c._MAX_PENDING, len(buf._pending)
        eq(buf._dropped, 50)
        assert buf._flush_signal.is_set(), "达批次阈值未置刷盘信号"


def test_call_stat_prune():
    """过期按天统计行由 prune 删除，近期数据不受影响。"""
    from call_stat.storage import StatStorage
    with tempfile.TemporaryDirectory() as d:
        st = StatStorage(Path(d) / "call_sum.db")
        st.startup()
        today = date.today().isoformat()
        st.apply_delta({"2020-01-01": 3, today: 5},
                       {("2020-01-01", "article_hit"): 2, (today, "article_hit"): 4})
        assert st.prune(365) >= 2
        total, by_business = st.read_day(today)
        eq(total, 5)
        eq(by_business["article_hit"], 4)


def test_flush_error_logs_throttled():
    """持续落库失败时 ERROR 日志节流，不随重试次数线性膨胀。"""
    from app_config import load_settings
    from call_stat import counter as cc_mod
    from req_log import collector as c
    with tempfile.TemporaryDirectory() as d:
        # 让 sqlite 必然写失败：把 db 路径指向一个目录
        bad = Path(d) / "not_a_file"
        bad.mkdir()
        cfg = dict(load_settings()["req_log"])
        cfg["DB_PATH"] = bad
        buf = c.RequestLogBuffer(cfg)
        buf.append(c.table_name(date.today().isoformat()), ("d", "t", "u", "q", "k"))
        logged = []
        orig = c.safe_log
        c.safe_log = lambda level, msg: logged.append((level, msg))
        try:
            for _ in range(5):
                try:
                    buf.flush()
                except Exception:
                    pass
        finally:
            c.safe_log = orig
        errors = [x for x in logged if x[0] == "error"]
        eq(len(errors), 1, "连续失败应只打一条节流告警")
        assert "落库失败" in errors[0][1]

        scfg = dict(load_settings()["call_stat"])
        scfg["DB_PATH"] = bad
        stat = cc_mod.CallCounter(scfg)
        stat.record_http()
        stat_logged = []
        orig2 = cc_mod.safe_log
        cc_mod.safe_log = lambda level, msg: stat_logged.append((level, msg))
        try:
            for _ in range(5):
                try:
                    stat.flush()
                except Exception:
                    pass
        finally:
            cc_mod.safe_log = orig2
        eq(len([x for x in stat_logged if x[0] == "warning"]), 1,
           "统计侧连续失败应只打一条节流告警")
