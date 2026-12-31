"""在线冒烟：需先启动服务。默认取根 .env 的 WGT_PORT，可用 WGT_SMOKE_BASE_URL 覆盖。

不依赖 pytest。统计旁路按设计降级时记为 SKIP，不算主链路失败。
"""
import os
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from app_config import resolve_port  # noqa: E402

BASE_URL = (os.environ.get("WGT_SMOKE_BASE_URL")
            or f"http://127.0.0.1:{resolve_port()}").rstrip("/")
URL = BASE_URL + "/api/chat_agent"
STAT_URL = BASE_URL + "/api/callStat"

CASES = [
    ("话术能力（已废弃）", {"question": "任意问题", "user": "网格通", "abilityCode": 0}),
    ("AI 助手·缴费意图", {"question": "15020868271 交400话费", "user": "网格通",
                        "abilityCode": 1, "phonenum": "13800138000"}),
    ("AI 助手·纯手机号", {"question": "15020868271", "user": "网格通", "abilityCode": 1}),
    ("产品宣发", {"question": "呼唤炮火", "user": "网格通", "abilityCode": 2,
                "phonenum": "13800138000"}),
    ("参数校验错误", {"question": "x", "user": "网格通", "abilityCode": 9}),
]


def post(payload: dict) -> dict:
    start = time.perf_counter()
    resp = requests.post(URL, json=payload, timeout=10)
    duration = time.perf_counter() - start
    assert resp.status_code == 200, f"HTTP {resp.status_code}"
    data = resp.json()
    assert {"question", "code", "msg"} <= set(data), f"响应缺字段: {data}"
    if data["code"] == 0:
        content = data["content"]
        assert "class" in content and "answer" in content, f"content 缺字段: {content}"
    print(f"  {duration:.3f}s  code={data['code']} msg={data['msg']}")
    return data


def main() -> int:
    print(f"冒烟目标：{URL}")
    failed, skipped = [], []
    for name, payload in CASES:
        try:
            print(f"[CASE] {name}")
            post(payload)
        except Exception as exc:
            failed.append((name, exc))
            print(f"  [FAIL] {type(exc).__name__}: {exc}")
    try:
        print("[CASE] GET /api/callStat")
        resp = requests.get(STAT_URL, params={"date": time.strftime("%Y-%m-%d")}, timeout=10)
        assert resp.status_code == 200
        data = resp.json()
        if data.get("code") == 1 and data.get("msg") == "统计查询失败":
            skipped.append("GET /api/callStat")
            print("  [SKIP] 统计旁路已按设计降级，主链路不受影响")
        else:
            assert data["code"] == 0 and "byBusiness" in data["result"]
            print(f"  callCount={data['result']['callCount']} "
                  f"byBusiness keys={len(data['result']['byBusiness'])}")
    except Exception as exc:
        failed.append(("GET /api/callStat", exc))
        print(f"  [FAIL] {type(exc).__name__}: {exc}")
    print(f"\n冒烟结果：{len(CASES) + 1 - len(failed) - len(skipped)} 通过 / "
          f"{len(skipped)} 跳过 / {len(failed)} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
