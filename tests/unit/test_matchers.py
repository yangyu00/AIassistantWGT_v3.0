"""匹配算法层单元测试：清洗、金额表驱动、规则匹配与降级。"""
from tests.unit.helpers import ROOT, eq


def test_text_and_money():
    from matchers.money_extractor import extract_money
    from matchers.text_clean import clean_and_transform_text, extract_and_clean_phone
    eq(clean_and_transform_text("AI-训战,订单123456"),
       "AI训战订单")  # 剔除 >=5 位连续数字、字母大写、去标点
    phones, rest = extract_and_clean_phone("15020868271 交400话费")
    eq(phones, ["15020868271"])
    eq(rest, "交400话费")
    eq(extract_money("交400话费"), "400")


def test_money_table():
    """专用金额抽取器表驱动回归用例（替换通用财经引擎后锁定行为）。"""
    from matchers.money_extractor import extract_money
    cases = [
        ("交400话费", "400"), ("充值100", "100"), ("缴费五十元", "50"),
        ("充200元", "200"), ("￥50", "50"), ("充值1000", "1000"),
        ("一百零八元", "108"), ("交400话费买流量", "400"),
        ("15020868271 交400话费", "400"), ("400元", "400"),
        ("充一百块", None), ("交了三千五百块", None), ("十块五", None),
        ("15020868271", None), ("纯文本无金额", None),
    ]
    for text, expected in cases:
        eq(extract_money(text), expected, f"extract_money({text!r})")


def test_rule_matcher():
    from matchers.rule_matcher import RuleMatcher, parse_condition, parse_stop_words
    groups = parse_condition("订购信息、办理的业务、（订购，业务）、已定业务")
    assert any(g["type"] == "and" and g["keywords"] == ["订购", "业务"] for g in groups)
    eq(parse_stop_words("测试、内部"), ["内部", "测试"])
    matcher = RuleMatcher([
        {"ID": "A", "话术": "（订购，业务）、账单", "停止词": ""},
        {"ID": "B", "话术": "新流程", "停止词": "内部测试"},
    ])
    eq(matcher.match("订购业务!"), "A")       # 清洗后文本判定，标点不干扰
    eq(matcher.match("内部测试 新流程"), None)  # 停止词短路
    eq(len(matcher), 2)


def test_sqlite_pragma_degradation():
    """特殊文件系统连 journal_mode PRAGMA 都失败时，配置语句不得直接 fail-fast。"""
    import sqlite3
    from src.sqlite_util import configure_connection

    class RejectingConn:
        def execute(self, sql):
            raise sqlite3.OperationalError("disk I/O error")

    eq(configure_connection(RejectingConn()), "delete")
