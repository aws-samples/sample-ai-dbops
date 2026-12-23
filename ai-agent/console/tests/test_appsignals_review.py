"""
리뷰에서 확인된 결함의 재발 방지 시험 (콘솔 백엔드, 오프라인. AWS 호출 없음).

  - 서비스 화면의 상태 점검 문장은 "최근 15m 최악 …" 형식이다 (그 문장이 조사 증상 → 에이전트 입력·Journal 로 간다)
  - _scrub: 노드 이름(ip-<주소>)과 대문자 호스트 이름도 가린다 (이 기능의 다른 필터들과 같은 범위)
  - ABNORMAL 기준 문장은 DB 대상의 실시간 상태(agent_api._rule_text)와 같은 표기다

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_appsignals_review.py
"""

import sys
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_appsignals"))

import agent_api  # noqa: E402
import appsig_kit as kit  # noqa: E402
import test_appsignals_api as api_kit  # noqa: E402

api_mod = api_kit.api_mod


# ───────────────────────────── 상태 점검의 판정 사유 ─────────────────────────────

def test_health_note_names_the_recent_window():
    api, _, _ = api_kit._series_api({"HC-APP-LATENCY-P99": [(50, 200.0), (10, 5000.0), (1, 210.0)]})
    row = api.health("order-api", api_kit.load_checks, agent_api.judge)["checks"][1]
    assert row["note"].startswith("최근 15m 최악 5000")


# ───────────────────────────── ABNORMAL 기준 문장 ─────────────────────────────

def test_rule_text_equals_the_existing_console_for_every_check():
    checks = agent_api._load_checks()
    assert "application" in checks and len(checks["application"]) == 6
    compared = 0
    for engine, rows in checks.items():
        for check in rows:
            assert api_mod.rule_text(check) == agent_api._rule_text(check), (engine, check["id"])
            compared += 1
    assert compared > 6
    by_id = {c["id"]: c for c in checks["application"]}
    assert api_mod.rule_text(by_id["HC-APP-FAULT-RATE"]).startswith("≥ ")
    assert ">=" not in "".join(api_mod.rule_text(c) for c in checks["application"])


# ───────────────────────────── _scrub ─────────────────────────────

def _node(ip: str, suffix: str = "") -> str:
    return "ip-" + ip.replace(".", "-") + suffix


def test_scrub_masks_node_names_that_embed_an_address():
    internal = "." + kit.REGION + ".compute.internal"
    for ip in [kit.PRIVATE_IP] + kit.MORE_PRIVATE:
        for name in (_node(ip), _node(ip, internal), _node(ip).upper()):
            out = api_mod.scrub_text(f"host {name} refused the connection", kit.ACCOUNT)
            assert ip.replace(".", "-") not in out, out
            assert out.startswith("host <node>") and out.endswith(" refused the connection"), out
            assert kit.leaks(out) == []
    # 주소 모양이 아닌 이름과 트레이스 id 는 그대로다
    for text in ("zip-1-2-3", "tip-10-20-30-47x", "ip-10-20", kit.TRACE_ID, "skip-1-2-3-4567"):
        assert api_mod.scrub_text(text, kit.ACCOUNT) == text, text


def test_scrub_masks_data_store_hosts_in_any_case():
    host = "db-x" + kit.RDS_SUFFIX
    cache = "master.demo-cache" + kit.CACHE_SUFFIX
    for text, kept in ((host, "db-x.rds"), (host.upper(), "DB-X.rds"), (host.title(), "Db-X.rds"),
                       (cache, "demo-cache.cache"), (cache.upper(), "DEMO-CACHE.cache")):
        out = api_mod.scrub_text(f"connect to {text}:5432 failed", kit.ACCOUNT)
        assert out == f"connect to {kept}:5432 failed", out
        assert "amazonaws" not in out.lower()
    other = "S3." + kit.REGION.upper() + ".AMAZONAWS" + ".COM"
    assert api_mod.scrub_text(other, kit.ACCOUNT) == "S3.aws"


def test_scrub_applies_to_whole_responses():
    doc = {"spans": [{"name": _node(kit.PRIVATE_IP, ".ec2.internal"), "exception": ("db-x" + kit.RDS_SUFFIX).upper(), "n": 5}]}
    out = api_mod.scrub(doc, kit.ACCOUNT)
    assert out == {"spans": [{"name": "<node>.ec2.internal", "exception": "DB-X.rds", "n": 5}]}
    assert kit.leaks(out) == []
