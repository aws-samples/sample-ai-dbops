"""The Korean text the servers send to the screen has an English text in the screen's dictionaries.

The servers write their messages in Korean. On the English screen the web console looks each sentence up in
src/i18n-server-en.js (and in the screen text dictionary src/i18n-en.js) and shows the English one
(i18n-display.js). ai-agent/console/web/i18n/server_texts.py lists the sentences the Python sources can produce;
a new or changed message must get its English there, or it stays Korean on the English screen.
"""
import importlib.util
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
WEB = {"installer": "installer/console/web/src", "agent": "ai-agent/console/web/src", "central": "central-console/peer-web/src"}
#: the server sources of each dictionary
SOURCES = {"installer": ["installer"], "agent": ["agent", "workflow"], "central": ["central"]}
ENTRY = re.compile(r'^  ("(?:[^"\\]|\\.)*"): ("(?:[^"\\]|\\.)*"),$', re.M)
PLACE = re.compile(r"\{\w+\}|%[sd]")


def dictionary(path):
    return {json.loads(key): json.loads(value) for key, value in ENTRY.findall(path.read_text(encoding="utf-8"))}


def survey():
    spec = importlib.util.spec_from_file_location("server_texts", ROOT / "ai-agent/console/web/i18n/server_texts.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.survey(list(module.TREES))


class ServerTextEnglish(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.found = survey()
        cls.server = {name: dictionary(ROOT / folder / "i18n-server-en.js") for name, folder in WEB.items()}
        cls.screen = {}
        for folder in WEB.values():
            cls.screen.update({key.strip(): value for key, value in dictionary(ROOT / folder / "i18n-en.js").items()})

    def test_the_survey_finds_the_messages(self):
        self.assertGreater(len(self.found["installer"]), 300)
        self.assertIn("12자리 계정 ID", self.found["installer"])
        # values become places, and a sentence put into another sentence is listed on its own
        self.assertIn("보안 그룹 {0}개{1}", self.found["installer"])
        self.assertIn(", VPC 피어링", self.found["installer"])
        self.assertIn("끄기 선택", self.found["installer"])

    def test_every_server_sentence_has_english(self):
        for name, trees in SOURCES.items():
            known = set(self.server[name]) | set(self.screen)
            for other in self.server.values():          # a sentence two servers share is kept once
                known |= set(other)
            missing = sorted(text for tree in trees for text in self.found[tree] if text not in known)
            self.assertEqual(missing, [], "add the English to %s/i18n-server-en.js" % WEB[name])

    def test_the_english_keeps_the_value_places_and_has_no_korean(self):
        for name, entries in self.server.items():
            self.assertGreater(len(entries), 300, name)
            for korean, english in entries.items():
                self.assertEqual(sorted(PLACE.findall(korean)), sorted(PLACE.findall(english)), korean)
                self.assertIsNone(re.search(r"[ㄱ-ㆎ가-힣]", english), korean)
                self.assertTrue(english.strip(), korean)

    def test_no_entry_is_left_for_a_message_that_no_longer_exists(self):
        for name, trees in SOURCES.items():
            current = {text for tree in trees for text in self.found[tree]}
            self.assertEqual(sorted(set(self.server[name]) - current), [], "remove from %s/i18n-server-en.js" % WEB[name])


if __name__ == "__main__":
    unittest.main()
