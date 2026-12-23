"""The Korean lines the installer scripts print into a job log have an English text.

A job screen shows the log of the script it ran. On the English screen a line written in both languages
("… / …") shows its English half; a line written in Korean only is looked up in web/src/i18n-log-en.js
(i18n-display.js). ai-agent/console/web/i18n/script_texts.py lists those lines from the scripts and the Python
helpers they run; a new Korean-only log line needs its English there, or it stays Korean on the English screen.
"""
import importlib.util
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]
ENTRY = re.compile(r'^  ("(?:[^"\\]|\\.)*"): ("(?:[^"\\]|\\.)*"),$', re.M)
PLACE = re.compile(r"\{\d+\}")
#: a line may also be a text of a screen or a server (the same sentence, kept once)
OTHERS = ("installer/console/web/src/i18n-en.js", "installer/console/web/src/i18n-server-en.js",
          "ai-agent/console/web/src/i18n-en.js", "ai-agent/console/web/src/i18n-server-en.js",
          "central-console/peer-web/src/i18n-en.js", "central-console/peer-web/src/i18n-server-en.js")


def dictionary(path):
    return {json.loads(key): json.loads(value) for key, value in ENTRY.findall((ROOT / path).read_text(encoding="utf-8"))}


class LogEnglish(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("script_texts", ROOT / "ai-agent/console/web/i18n/script_texts.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls.survey = module
        cls.lines = module.survey()
        cls.english = dictionary("installer/console/web/src/i18n-log-en.js")

    def test_the_survey_reads_shell_text_sql_messages_and_python_helpers(self):
        self.assertGreater(len(self.lines), 700)
        self.assertIn("✅ {0}: {1} ({2} series, 모두 최신)", self.lines)                    # a shell value becomes a place
        self.assertIn("(계획) 익스포터 지울 예정", self.lines)                               # a text nested in a command
        self.assertIn("사용자 데이터베이스 등록 {1}개, 실패 {2}개", self.lines)             # T-SQL PRINT joined with values
        self.assertTrue(any(".py:" in where[0] for where in self.lines.values()))               # a Python helper
        # a line written in both languages needs no entry: the screen shows its English half
        self.assertEqual([line for line in self.lines if self.survey.bilingual(line)], [])
        self.assertTrue(self.survey.bilingual("Deploying Grafana on EKS / EKS 에 Grafana 배포 중..."))
        self.assertTrue(self.survey.bilingual("EKS cluster ready with {0} nodes / EKS 클러스터 준비 완료 ({0}개 노드)"))
        # ... unless its Korean half carries a value the English half does not: that line needs its English
        self.assertIn("AMP metrics mirror / 지표 미러 워크스페이스: {0} (별칭 {1}, 범위 {2})", self.lines)
        # a sentence that ends in a command with a quoted text of its own: the command is a value
        self.assertIn("Metrics backend / 지표 백엔드: {0}{1}", self.lines)
        self.assertIn("AssumeRole 성공 (만료: {0})", self.lines)                              # … also in the middle of the sentence
        # a value with a text shown when it is unset, and another value inside: the sentence and that text are both read
        self.assertIn("db-role 라벨 동기화: {0} → {1}{2}", self.lines)
        self.assertIn("(이전: {0})", self.lines)
        self.assertIn("미설정", self.lines)

    def test_every_korean_only_log_line_has_english(self):
        known = set(self.english)
        for path in OTHERS:
            known |= {key.strip() for key in dictionary(path)}
        self.assertEqual(sorted(set(self.lines) - known), [], "add the English to installer/console/web/src/i18n-log-en.js")

    def test_the_english_keeps_the_value_places_and_has_no_korean(self):
        for korean, english in self.english.items():
            self.assertEqual(sorted(PLACE.findall(korean)), sorted(PLACE.findall(english)), korean)
            self.assertIsNone(re.search(r"[ㄱ-ㆎ가-힣]", english), korean)
            self.assertTrue(english.strip(), korean)

    def test_no_entry_is_left_for_a_line_that_is_gone(self):
        # 삭제: a value inside a list, which the survey does not see as a line of its own
        self.assertEqual(sorted(set(self.english) - set(self.lines) - {"삭제"}), [])


if __name__ == "__main__":
    unittest.main()
