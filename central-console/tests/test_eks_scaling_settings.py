"""EKS 자동 증설 노드 스케일링 설정 전용 테스트(production/workshop 공용).

mock 전용이다. 실 AWS/EKS/kubectl/STS 호출이 없고 파일도 쓰지 않는다
(build_changes 는 변경안 dict 만 돌려준다). 따라서 이 테스트 통과는 "설정 계약이
맞다"는 뜻이고, 실제 노드 증설이나 라이브 상태 검증을 뜻하지 않는다.
"""
import ast
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import settings as S  # noqa: E402
from dbops_console.collection import ConfigError, safe_yaml  # noqa: E402

VARIANT = S.variant(REPO)
AUTOSCALER_CONFIG_REL = "scripts/lib/dbops_autoscaler/config.py"
#: 설치 스크립트와 콘솔이 같은 값을 소비하는지 검사할 때 쓰는 변종별 좌표.
INSTALLER_REL = "deploy.sh" if VARIANT == "production" else "deploy-all.sh"
MAX_KEY = "eks.node_max" if VARIANT == "production" else "env.EKS_NODE_MAX"
MAX_TOKEN = ".eks.node_max" if VARIANT == "production" else "EKS_NODE_MAX"
ENABLED_KEY = ("eks.autoscaler.enabled" if VARIANT == "production"
               else "env.EKS_AUTOSCALER_ENABLED")
#: 기본 5 가 아닌 끝단 전달값. 5 하드코딩이면 이 값이 저장 결과에 남지 않는다.
NON_DEFAULT_MAX = 8
#: 상한 조정으로 읽히는 문구. 최대 행 밖에서는 쓰지 않는다(공통 note 에 두면 bool 행에서도
#: 숫자 상한을 조정하는 것처럼 읽힌다).
CEILING_ADJUST_PHRASES = ("최대값은 이 항목으로 조정", "최대값은 이 설정으로 조정")
MIN_KEY = None if VARIANT == "production" else "env.EKS_NODE_MIN"
COUNT_KEY = None if VARIANT == "production" else "env.EKS_NODE_COUNT"
#: 라이브 조회 없이 안전을 보장했다고 읽힐 문구는 안내에 있어선 안 된다.
FORBIDDEN_CLAIMS = ("안전 검증 완료", "실시간 안전 검증", "라이브 상태를 검증",
                    "현재 노드 상태를 확인했", "증설이 보장")


def _spec_rows():
    _, rows = S._specs(REPO)
    return {row["key"]: row for row in rows}


def _read(relative):
    path = REPO / relative
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None


def _module_literals(relative, names):
    """모듈을 import 하지 않고 AST 로 상단 상수만 읽는다. 파일이 없으면 None."""
    text = _read(relative)
    if text is None:
        return None
    found = {}
    for node in ast.parse(text).body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in names:
                found[target.id] = node.value.value
    return found


def _line_comment(text, key):
    """`key:` 를 선언한 줄의 꼬리 주석. 줄이 없으면 None, 주석이 없으면 빈 문자열."""
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith(key + ":") or stripped == key + ":":
            head, _, tail = line.partition("#")
            return tail.strip() if _ else ""
    return None


def _installer_carries(token):
    text = _read(INSTALLER_REL)
    return text is not None and token in text


def _pretend_wired(*tokens):
    """지정 토큰만 설치 스크립트에 있는 것처럼 보이게 하는 mock.

    다른 행의 배선 판정은 실제 파일 내용을 그대로 쓴다(관계 없는 설정까지 편집 가능으로
    열려 다른 교차검증이 깨지는 것을 막는다).
    """
    original = S._reader_carries
    allowed = set(tokens)

    def fake(repo, cache, relative, token):
        if token in allowed:
            return True
        return original(repo, cache, relative, token)

    return mock.patch.object(S, "_reader_carries", fake)


class TestScalingContract(unittest.TestCase):
    def setUp(self):
        self.rows = _spec_rows()
        self.catalog = {row["key"]: row for row in S.catalog(REPO)}

    def test_floor_and_ceiling_match_autoscaler_validator(self):
        self.assertEqual((S.EKS_NODES_FLOOR, S.EKS_NODES_CEILING), (3, 100))
        literals = _module_literals(AUTOSCALER_CONFIG_REL,
                                    {"MIN_NODES_FLOOR", "MAX_NODES_CEILING"})
        if literals is None:
            # 스테이지에 오토스케일러 모듈이 아직 없다(설치 배선 담당 영역).
            # 모듈이 들어오는 순간 이 테스트가 두 경계의 불일치를 잡는다.
            self.assertFalse((REPO / AUTOSCALER_CONFIG_REL).exists())
            return
        self.assertEqual(literals.get("MIN_NODES_FLOOR"), S.EKS_NODES_FLOOR)
        self.assertEqual(literals.get("MAX_NODES_CEILING"), S.EKS_NODES_CEILING)

    def test_defaults_are_three_three_five(self):
        self.assertEqual((S.EKS_DEFAULT_NODE_MIN, S.EKS_DEFAULT_NODE_COUNT,
                          S.EKS_DEFAULT_NODE_MAX), (3, 3, 5))
        self.assertEqual(self.rows[MAX_KEY]["default"], 5)
        if VARIANT == "workshop":
            self.assertEqual(self.rows["env.EKS_NODE_MIN"]["default"], 3)
            self.assertEqual(self.rows["env.EKS_NODE_COUNT"]["default"], 3)

    def test_max_row_bounds_are_the_contract_not_the_default(self):
        row = self.rows[MAX_KEY]
        self.assertEqual(row["type"], "int")
        self.assertEqual(row["min"], S.EKS_NODES_FLOOR)
        self.assertEqual(row["max"], S.EKS_NODES_CEILING)
        # 상한이 5 로 고정돼 있으면 "최대값은 파라미터로 조정" 이 성립하지 않는다.
        self.assertNotEqual(row["max"], S.EKS_DEFAULT_NODE_MAX)
        self.assertEqual(self.catalog[MAX_KEY]["min"], S.EKS_NODES_FLOOR)
        self.assertEqual(self.catalog[MAX_KEY]["max"], S.EKS_NODES_CEILING)

    def test_autoscaler_enabled_default_on_and_no_scale_down_knob(self):
        self.assertIs(self.rows[ENABLED_KEY]["default"], True)
        self.assertEqual(self.rows[ENABLED_KEY]["type"], "bool")
        lowered = [key.lower() for key in self.rows]
        self.assertFalse([key for key in lowered if "scale_down" in key or "scaledown" in key])

    def test_note_states_runtime_refusal_and_claims_no_live_check(self):
        for key in (MAX_KEY, ENABLED_KEY):
            note = self.catalog[key]["note"]
            self.assertIn("max_decrease_refused", note, key)
            self.assertIn("max_below_live_desired", note, key)
            self.assertIn("실제 AWS/EKS 를 조회하지 않는", note, key)
            self.assertIn("자동 축소는 OFF", note, key)
            self.assertIn(S.SAVED_NOT_DEPLOYED, note, key)
            for claim in FORBIDDEN_CLAIMS:
                self.assertNotIn(claim, note, key)

    def test_each_scaling_row_note_opens_with_its_own_role(self):
        self.assertIn("이 항목이 자동 증설 총 대수 상한이다",
                      self.catalog[MAX_KEY]["note"])
        self.assertIn("ON/OFF 스위치이며 숫자 상한을 조정하지 않는다",
                      self.catalog[ENABLED_KEY]["note"])
        if MIN_KEY:
            self.assertIn("노드그룹 최소 대수", self.catalog[MIN_KEY]["note"])
            self.assertIn("바닥값", self.catalog[MIN_KEY]["note"])
            self.assertIn("초기 희망 대수", self.catalog[COUNT_KEY]["note"])

    def test_rows_other_than_max_do_not_read_as_ceiling_adjusters(self):
        for key in [k for k in (MIN_KEY, COUNT_KEY, ENABLED_KEY) if k]:
            row = self.catalog[key]
            for phrase in CEILING_ADJUST_PHRASES:
                self.assertNotIn(phrase, row["note"], key)
                self.assertNotIn(phrase, row["description"], key)
            self.assertIn(S.EKS_MAX_ROW_LABEL + "' 항목", row["note"], key)
        self.assertIn("고치는 항목은 이것 하나다", self.catalog[MAX_KEY]["note"])

    def test_min_description_no_longer_calls_itself_a_scale_down_floor(self):
        if not MIN_KEY:
            # production 은 node_min 을 개별 행으로 열지 않는다(eks 블록 잠금 유지).
            self.assertNotIn("eks.node_min", self.rows)
            self.assertNotIn("env.EKS_NODE_MIN", self.rows)
            return
        description = self.catalog[MIN_KEY]["description"]
        self.assertNotIn("자동 축소 하한", description)
        self.assertIn("자동 축소가 OFF", description)
        self.assertIn("상한이 아니다", description)

    def test_shared_tail_is_the_same_text_on_every_scaling_row(self):
        for key in [k for k in (MIN_KEY, COUNT_KEY, MAX_KEY, ENABLED_KEY) if k]:
            note = self.catalog[key]["note"]
            self.assertTrue(note.endswith(S.EKS_SCALING_NOTE_COMMON), key)
            self.assertNotEqual(note, S.EKS_SCALING_NOTE_COMMON, key)

    def test_numeric_range_sentence_is_absent_from_the_on_off_row(self):
        self.assertNotIn(S.EKS_NODE_RANGE_NOTE, self.catalog[ENABLED_KEY]["note"])
        self.assertNotIn("허용 범위", self.catalog[ENABLED_KEY]["note"])
        for key in [k for k in (MIN_KEY, COUNT_KEY, MAX_KEY) if k]:
            self.assertIn(S.EKS_NODE_RANGE_NOTE, self.catalog[key]["note"], key)

    def test_source_ref_points_at_the_installer_token(self):
        self.assertEqual(S.source_ref(self.rows[MAX_KEY]), (INSTALLER_REL, MAX_TOKEN))
        if VARIANT == "production":
            self.assertTrue((REPO / INSTALLER_REL).is_file(), INSTALLER_REL)
        row = self.catalog[MAX_KEY]
        wired = _installer_carries(MAX_TOKEN)
        self.assertEqual(row["editable"], wired)
        self.assertEqual(row["source_ref"], INSTALLER_REL)
        if not wired:
            # 설치 스크립트가 이 변수를 읽지 않으면 저장이 배포에 닿지 않으므로 잠긴다.
            self.assertEqual(row["noneditable_reason"], S.UNWIRED_REASON)

    def test_production_block_stays_locked_except_the_max_key(self):
        if VARIANT != "production":
            return
        block = self.catalog["eks"]
        self.assertFalse(block["editable"])
        self.assertIn("eks.node_max", block["noneditable_reason"])
        self.assertIn("node_min/node_count", block["noneditable_reason"])
        self.assertEqual({key for key in self.rows if key == "eks" or key.startswith("eks.")},
                         {"eks", "eks.node_max", "eks.autoscaler.enabled"})
        # 인프라 키는 개별 해제 대상이 아니다.
        for key in ("eks.cluster_name", "eks.version", "eks.node_instance_type",
                    "eks.vpc_id", "eks.subnet_ids", "eks.node_min", "eks.node_count"):
            self.assertNotIn(key, self.rows, key)

    def test_production_consumption_chain_reaches_the_nodegroup_ceiling(self):
        if VARIANT != "production":
            return
        installer = _read(INSTALLER_REL) or ""
        self.assertIn(".eks.node_max", installer)
        self.assertIn("maxSize: ${EKS_NODE_MAX}", installer)

    def test_autoscaler_enabled_row_is_fail_closed_until_declared_and_wired(self):
        row = self.catalog[ENABLED_KEY]
        if VARIANT != "production":
            self.assertEqual(row["editable"], _installer_carries("EKS_AUTOSCALER_ENABLED"))
            return
        declared = isinstance(safe_yaml(_read("config.yaml") or "", "config.yaml"), dict) and \
            S._dig(safe_yaml(_read("config.yaml"), "config.yaml"), "eks.autoscaler.enabled") is not None
        if row["editable"]:
            self.assertTrue(declared and _installer_carries(".eks.autoscaler.enabled"))
        else:
            self.assertIn(row["noneditable_reason"], (S.UNWIRED_REASON, S.ABSENT_REASON))


class TestNonDefaultMaxDelivery(unittest.TestCase):
    """기본 5 가 아닌 8 을 UI 저장 경로로 흘려 설치 설정까지 그 값이 남는지 본다."""

    def _validate(self, value):
        with _pretend_wired(MAX_TOKEN):
            return S.validate(REPO, {"values": {MAX_KEY: value}})

    def _changes(self, value):
        with _pretend_wired(MAX_TOKEN):
            return S.build_changes(REPO, {"values": {MAX_KEY: value}})

    def test_non_default_max_eight_is_accepted_and_marked_changed(self):
        result = self._validate(NON_DEFAULT_MAX)
        self.assertEqual(result["values"][MAX_KEY], NON_DEFAULT_MAX)
        self.assertEqual(result["changed"], [MAX_KEY])
        self.assertFalse(result["no_op"])
        self.assertTrue(any(S.SAVED_NOT_DEPLOYED == note for note in result["notes"]))
        for note in result["notes"]:
            for claim in FORBIDDEN_CLAIMS:
                self.assertNotIn(claim, note)

    def test_non_default_max_eight_reaches_the_installer_source(self):
        changes = self._changes(NON_DEFAULT_MAX)
        self.assertEqual(len(changes), 1)
        change = changes[0]
        self.assertEqual(change["note"], S.SAVED_NOT_DEPLOYED)
        if VARIANT == "workshop":
            self.assertEqual(change["path"], S.STATE_REL)
            stored = json.loads(change["after_text"])
            self.assertEqual(stored["EKS_NODE_MAX"], NON_DEFAULT_MAX)
            self.assertNotEqual(stored["EKS_NODE_MAX"], S.EKS_DEFAULT_NODE_MAX)
            return
        self.assertEqual(change["path"], "config.yaml")
        self.assertIn("node_max: %d" % NON_DEFAULT_MAX, change["after_text"])
        doc = safe_yaml(change["after_text"], "config.yaml")
        before = safe_yaml(change["before_text"], "config.yaml")
        self.assertEqual(doc["eks"]["node_max"], NON_DEFAULT_MAX)
        # 상한만 바뀌고 나머지 eks 키는 그대로여야 한다.
        for key in before["eks"]:
            if key != "node_max":
                self.assertEqual(doc["eks"][key], before["eks"][key], key)
        # 주석 보존: 그 줄의 꼬리 주석을 문구 고정 없이 before 와 그대로 비교한다
        # (설치 담당이 주석 문구를 바꿔도 보존 계약만 검사한다).
        self.assertEqual(_line_comment(change["after_text"], "node_max"),
                         _line_comment(change["before_text"], "node_max"))

    def test_workshop_env_export_carries_the_saved_max(self):
        if VARIANT != "workshop":
            return
        state = {"EKS_NODE_MAX": NON_DEFAULT_MAX}
        with _pretend_wired(MAX_TOKEN), mock.patch.object(S, "_state", lambda repo: dict(state)):
            self.assertEqual(S.load_env(REPO)["EKS_NODE_MAX"], NON_DEFAULT_MAX)
            state["EKS_NODE_MAX"] = S.EKS_NODES_CEILING + 1
            with self.assertRaises(ConfigError):
                S.load_env(REPO)

    def test_ceiling_edge_and_out_of_range(self):
        self.assertEqual(self._validate(S.EKS_NODES_CEILING)["values"][MAX_KEY],
                         S.EKS_NODES_CEILING)
        for bad in (S.EKS_NODES_CEILING + 1, S.EKS_NODES_FLOOR - 1, 0, -1, True, "8", 8.0, None):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                self._validate(bad)

    def test_locked_max_cannot_be_saved_without_wiring(self):
        if _installer_carries(MAX_TOKEN):
            return
        with self.assertRaises(ConfigError):
            S.validate(REPO, {"values": {MAX_KEY: NON_DEFAULT_MAX}})


class TestInvariant(unittest.TestCase):
    """3 <= min <= 초기(desired) <= max <= 100 을 검증기와 같은 경계로 본다."""

    def test_helper_rejects_desired_above_max(self):
        for low, want, high in ((3, 6, 5), (4, 3, 5), (3, 3, 2)):
            with self.assertRaises(ConfigError, msg="%d/%d/%d" % (low, want, high)):
                S._eks_checks(REPO, "workshop",
                              {"env.EKS_NODE_MIN": low, "env.EKS_NODE_COUNT": want,
                               "env.EKS_NODE_MAX": high}, [], {})

    def test_helper_accepts_defaults_and_raised_ceiling(self):
        for low, want, high in ((3, 3, 5), (3, 3, NON_DEFAULT_MAX), (4, 4, 4),
                                (3, 3, S.EKS_NODES_CEILING)):
            notes = []
            S._eks_checks(REPO, "workshop",
                          {"env.EKS_NODE_MIN": low, "env.EKS_NODE_COUNT": want,
                           "env.EKS_NODE_MAX": high}, notes, {})
            self.assertEqual(notes, [], "%d/%d/%d" % (low, want, high))

    def test_helper_rejects_ceiling_breach_from_locked_source(self):
        with self.assertRaises(ConfigError):
            S._eks_checks(REPO, "workshop",
                          {"env.EKS_NODE_MIN": 3, "env.EKS_NODE_COUNT": 3,
                           "env.EKS_NODE_MAX": S.EKS_NODES_CEILING + 1}, [], {})

    def test_workshop_cross_check_rejects_initial_above_max(self):
        if VARIANT != "workshop":
            return
        with _pretend_wired("EKS_NODE_MIN", "EKS_NODE_COUNT", "EKS_NODE_MAX"):
            S.validate(REPO, {"values": {"env.EKS_NODE_MIN": 4, "env.EKS_NODE_COUNT": 4,
                                         "env.EKS_NODE_MAX": NON_DEFAULT_MAX}})
            for bad in ({"env.EKS_NODE_COUNT": 6},
                        {"env.EKS_NODE_MIN": 4, "env.EKS_NODE_COUNT": 3},
                        {"env.EKS_NODE_MAX": 4, "env.EKS_NODE_MIN": 5}):
                with self.assertRaises(ConfigError, msg=repr(bad)):
                    S.validate(REPO, {"values": bad})

    def test_production_floor_violation_is_reported_not_silently_passed(self):
        if VARIANT != "production":
            return
        doc = safe_yaml(_read("config.yaml"), "config.yaml")
        low = doc["eks"]["node_min"]
        notes = []
        S._eks_checks(REPO, "production", {"eks.node_max": NON_DEFAULT_MAX}, notes, {})
        floor_notes = [note for note in notes if "node_min" in note]
        if low < S.EKS_NODES_FLOOR:
            self.assertTrue(floor_notes)
            self.assertIn("config_invalid", floor_notes[0])
        else:
            self.assertEqual(floor_notes, [])

    def test_production_locked_keys_are_read_from_the_config_file(self):
        if VARIANT != "production":
            return
        doc = safe_yaml(_read("config.yaml"), "config.yaml")
        low, want, high = S._eks_scaling(REPO, "production", {}, {})
        self.assertEqual((low, want, high),
                         (doc["eks"]["node_min"], doc["eks"]["node_count"], doc["eks"]["node_max"]))
        _, _, saved = S._eks_scaling(REPO, "production", {"eks.node_max": NON_DEFAULT_MAX}, {})
        self.assertEqual(saved, NON_DEFAULT_MAX)


if __name__ == "__main__":
    unittest.main()
