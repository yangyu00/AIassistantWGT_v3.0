"""配置层单元测试：唯一来源、语法、端口 fail-fast、模板同步。"""
import tempfile
from pathlib import Path

from tests.unit.helpers import ROOT, eq


def test_env_syntax():
    from src.env_reader import read_env_file
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / ".env"
        p.write_text("# 整行注释\nKEY=VALUE\nBROKEN LINE\nSPACED = x \n", encoding="utf-8")
        cfg, existed = read_env_file(p)
        eq(existed, True)
        eq(cfg, {"KEY": "VALUE", "SPACED": "x"})
        missing, existed2 = read_env_file(Path(d) / "nope.env")
        eq((missing, existed2), ({}, False))


def test_port():
    from app_config import DEFAULT_PORT, resolve_port
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / ".env"
        p.write_text("WGT_PORT=9100\n", encoding="utf-8")
        eq(resolve_port(p), 9100)
        p.write_text("# 无端口键\n", encoding="utf-8")
        eq(resolve_port(p), DEFAULT_PORT)
        for bad in ("WGT_PORT=abc\n", "WGT_PORT=70000\n"):
            p.write_text(bad, encoding="utf-8")
            try:
                resolve_port(p)
                raise AssertionError("非法端口未 fail-fast")
            except ValueError:
                pass


def test_settings_single_source():
    """键表 / 模板 / 分组结构不变量；不锁死配置取值，运维改合法值不应让自检变红。"""
    from app_config import DEFAULTS, load_settings, resolve_port
    from src.env_reader import read_env_file
    env, ok_env = read_env_file(ROOT / ".env")
    example, ok_example = read_env_file(ROOT / ".env.example")
    assert ok_env and ok_example
    # 结构不变量：实际配置、键模板、内置默认值三者键集合一致；模板值就是默认值
    eq(set(env), set(DEFAULTS), "实际配置键与唯一键表不一致")
    eq(set(example), set(DEFAULTS), "键模板与唯一键表不一致")
    eq(example, DEFAULTS, ".env.example 应逐键等于内置默认值")
    eq(len(DEFAULTS), len(set(DEFAULTS)))

    settings = load_settings()
    eq(set(settings), {"app", "matchers", "services", "call_stat", "req_log"})
    eq(set(settings["matchers"]),
       {"VECTOR_ENABLED", "VECTOR_MODEL_PATH", "VECTOR_SIMILARITY_THRESHOLD",
        "FUZZY_SCORE_THRESHOLD"})
    eq(set(settings["services"]),
       {"KNOWLEDGE_DB_PATH", "RECHARGE_SLOT_ID", "FUZZY_TOP_K", "EXECUTOR_MAX_WORKERS",
        "RULE_MATCH_CLEANED_TEXT", "ARTICLE_PHONENUM_IN_OTHER", "RECALL_CACHE_SIZE",
        "RECALL_BREAKER_FAILURES", "RECALL_BREAKER_COOLDOWN_SEC"})
    eq(set(settings["call_stat"]), {"FLUSH_THRESHOLD", "DB_PATH"})
    eq(set(settings["req_log"]), {"DB_PATH", "RETENTION_DAYS"})
    # 装配结果必须与当前 .env 取值一致（改配置重跑自检仍通过，不依赖固定数值）
    eq(settings["app"]["PORT"], resolve_port(), "装配端口与实际生效端口不一致")
    eq(settings["services"]["RECHARGE_SLOT_ID"], env["RECHARGE_SLOT_ID"])
    eq(settings["services"]["FUZZY_TOP_K"], int(env["FUZZY_TOP_K"]))
    eq(settings["services"]["EXECUTOR_MAX_WORKERS"], int(env["EXECUTOR_MAX_WORKERS"]))
    eq(settings["services"]["RECALL_CACHE_SIZE"], int(env["RECALL_CACHE_SIZE"]))
    eq(settings["call_stat"]["FLUSH_THRESHOLD"], int(env["CALL_STAT_FLUSH_THRESHOLD"]))
    eq(settings["req_log"]["RETENTION_DAYS"], int(env["REQ_LOG_RETENTION_DAYS"]))
    assert settings["matchers"]["VECTOR_MODEL_PATH"].is_absolute()
    assert settings["services"]["KNOWLEDGE_DB_PATH"].is_absolute()

    # 分包 .env / config.py 必须已清除，避免配置面重新碎片化
    for pkg in ("call_stat", "matchers", "req_log", "services"):
        assert not (ROOT / pkg / ".env").exists(), f"{pkg} 仍存在分包 .env"
        assert not (ROOT / pkg / ".env.example").exists(), f"{pkg} 仍存在分包模板"
    for rel in ("call_stat/config.py", "matchers/config.py",
                "req_log/config.py", "services/db_config.py"):
        assert not (ROOT / rel).exists(), f"{rel} 仍存在分包装配模块"


def test_dtos():
    from models.dtos import AbilityCode, ChatRequestDTO, ContentDTO
    from pydantic import ValidationError
    args = ChatRequestDTO(question="交400话费", user="网格通", abilityCode=1)
    eq(args.abilityCode, AbilityCode.AI_ASSISTANT)
    try:
        ChatRequestDTO(question="x", user="其他", abilityCode=1)
        raise AssertionError("user 未做强校验")
    except ValidationError:
        pass
    content = ContentDTO(answer="x", class_type=2)
    eq(content.model_dump(by_alias=True)["class"], 2)


def test_response_builder():
    import json
    from services.response_builder import article_other_json, error_response, success_response
    ok = success_response("q", "id", "success", 1, None)
    eq((ok.code, ok.msg), (0, "success"))
    bad = error_response("q", "参数校验错误")
    eq((bad.code, bad.msg, bad.content.answer), (1, "参数校验错误", "系统异常"))
    other = json.loads(article_other_json("img", "link", "标题", "13800138000"))
    eq(other, {"imagelink": "img", "jumplink": "link", "title": "标题",
               "phoneNumber": "13800138000"})
