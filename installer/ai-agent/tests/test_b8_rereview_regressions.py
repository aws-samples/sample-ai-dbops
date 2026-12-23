"""B8 재검토(2026-10-21) 회귀 고정 — 정적/순수 로직 검증.

이번 턴 수정 4건의 회귀를 고정한다:
  - 지적2: require_action_allowed 가 bind 없이 grade=None 이면 silver 가 아니라 gold(fail-closed).
           근거 함수 _trusted_grade(None, None) == "gold".
  - 지적4: trigger.runtime 과 lambda.aiops_common 의 _env_bool 토큰셋이 동일(좁은 집합).
           disabled/y/t/n/f 는 양쪽 모두 미인식(ValueError)이어야 한다.
  - B8-M05: aiops_common._rds_context 가 멤버 목록에 없는 인스턴스를 "member" 로 단정하지 않고
            member-unverified + member_not_listed 로 표시(정적 소스 고정).
  - 지적3: explain_analyze_query 가 SQL 검증을 승인 소비(require_approval)보다 먼저 수행(정적 순서 고정).

DB·네트워크·배포 없음. pglast 등 무거운 의존 불필요(순수 함수/소스 검사).
실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "lambda"))


class TestEnvBoolTokenSetsUnified(unittest.TestCase):
    """[지적4] runtime 과 aiops_common 의 불리언 토큰셋이 동일해야 한다."""

    def test_token_sets_identical(self):
        from trigger import runtime as rt
        import aiops_common as ac
        self.assertEqual(set(rt._TRUE_TOKENS), set(ac._TRUE_TOKENS))
        self.assertEqual(set(rt._FALSE_TOKENS), set(ac._FALSE_TOKENS))

    def test_ambiguous_tokens_rejected_both(self):
        # disabled/y/t/n/f 는 어느 쪽도 인식하지 않아야 한다(좁은 집합).
        from trigger import runtime as rt
        import aiops_common as ac
        for tok in ("disabled", "y", "t", "n", "f"):
            self.assertNotIn(tok, rt._TRUE_TOKENS)
            self.assertNotIn(tok, rt._FALSE_TOKENS)
            self.assertNotIn(tok, ac._TRUE_TOKENS)
            self.assertNotIn(tok, ac._FALSE_TOKENS)

    def test_env_bool_rejects_unknown(self):
        from trigger import runtime as rt
        os.environ["_B8_TEST_FLAG"] = "disabled"
        try:
            with self.assertRaises(ValueError):
                rt._env_bool("_B8_TEST_FLAG", True)
        finally:
            del os.environ["_B8_TEST_FLAG"]


class TestTrustedGradeFailClosed(unittest.TestCase):
    """[지적2] 신뢰 소스 없으면 silver 가 아니라 gold(fail-closed)."""

    def test_no_env_no_tag_is_gold(self):
        import importlib
        sys.path.insert(0, str(ROOT / "security"))
        ag = importlib.import_module("action_guard")
        os.environ.pop("AIOPS_TARGET_GRADE", None)
        # db_identifier=None 이면 태그 조회도 불가 → gold
        self.assertEqual(ag._trusted_grade(None, None), "gold")
        # 모델이 bronze 를 넘겨도(passed) 신뢰하지 않는다 → gold
        self.assertEqual(ag._trusted_grade("bronze", None), "gold")

    def test_env_overrides(self):
        import importlib
        sys.path.insert(0, str(ROOT / "security"))
        ag = importlib.import_module("action_guard")
        os.environ["AIOPS_TARGET_GRADE"] = "silver"
        try:
            self.assertEqual(ag._trusted_grade(None, None), "silver")
        finally:
            del os.environ["AIOPS_TARGET_GRADE"]


class TestStaticSourceInvariants(unittest.TestCase):
    """[B8-M05][지적3] 소스 레벨 불변식 고정(실행 의존 없는 정적 검사)."""

    def test_member_not_listed_in_rds_context(self):
        ac = (ROOT / "lambda" / "aiops_common.py").read_text(encoding="utf-8")
        self.assertIn("member_not_listed", ac)
        self.assertIn('"member-unverified"', ac)

    def test_explain_analyze_validates_before_approval(self):
        src = (ROOT / "tools" / "db_diagnostic_tools.py").read_text(encoding="utf-8")
        i = src.find("def explain_analyze_query")
        self.assertGreater(i, 0)
        body = src[i:i + 2000]
        pos_validate = body.find("validate_single_read_query")
        pos_approve = body.find('require_approval("postgresql", "EXPLAIN_ANALYZE"')
        self.assertGreater(pos_validate, 0)
        self.assertGreater(pos_approve, 0)
        self.assertLess(pos_validate, pos_approve,
                        "SQL 검증이 승인 소비보다 먼저여야 한다(지적3)")

    def test_require_action_allowed_grade_fail_closed(self):
        ag = (ROOT / "security" / "action_guard.py").read_text(encoding="utf-8")
        self.assertIn('get("grade") or _trusted_grade(None, tgt)', ag)


if __name__ == "__main__":
    unittest.main()
