"""개행 보존 회귀시험 — 중앙관리 UI 저장 경로가 수정 대상 줄 외의 바이트를 바꾸지 않는지.

browser-r2/EOL_FINDING.json 의 실제 결함(양판 custom-metrics/monitoring-config.yaml 의
CRLF 167개가 전부 LF 로 바뀜)을 고정하고, 동시 변경·복구·증명 불가 상황의 fail-closed 를
음성시험으로 확인한다. 파일 쓰기는 테스트 임시 폴더에만 하고 원판 트리는 바이트 복사로
읽기만 한다. 네트워크·자식 프로세스·AWS/DB/Docker/Git 호출은 없다.
"""
import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import collection as Col  # noqa: E402
from dbops_console import custom_scripts as Scripts  # noqa: E402
from dbops_console import store as Store_module  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.store import Store  # noqa: E402

TARGET = b"    interval: 10  # keep this comment\n"
BODY = (b"tiers:\n"
        b"  realtime:\n"
        b"    unit: seconds\n"
        + TARGET +
        b"  standard:\n"
        b"    unit: minutes\n"
        b"    interval: 1\n")

CRLF = BODY.replace(b"\n", b"\r\n")
LF = BODY
MIXED = b"".join(part + (b"\r\n" if index % 2 else b"\n")
                 for index, part in enumerate(BODY.rstrip(b"\n").split(b"\n")))
NO_FINAL_NEWLINE = CRLF.rstrip(b"\r\n")
CR_ONLY = BODY.replace(b"\n", b"\r")

STYLES = {"crlf": CRLF, "lf": LF, "mixed": MIXED,
          "crlf_without_final_newline": NO_FINAL_NEWLINE, "cr_only": CR_ONLY}

REL = "custom-metrics/monitoring-config.yaml"
OTHER = "custom-metrics/other-config.yaml"

#: 이 저장소에서 콘솔이 편집 대상으로 읽는 실제 CRLF 파일들(판본에 없으면 건너뛰지 않고 제외된다).
REAL_CRLF_CANDIDATES = (REL, "config/management.example.yaml",
                        "config/management.bootstrap-example.yaml", "config.yaml")


def normalized(data: bytes) -> str:
    """콘솔 읽기 경로와 같은 유니버설 개행 해석."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def repo_with(self, data, relative=REL, extra=None):
        repo = self.root / ("repo-%d" % len(list(self.root.glob("repo-*"))))
        for path, payload in [(relative, data)] + list((extra or {}).items()):
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        store = Store(repo / "state/console.sqlite3", repo)
        return repo, repo / relative, store

    def entries(self, *rows):
        return [{"path": path, "before_text": before, "after_text": after}
                for path, before, after in rows]

    def draft(self, store, files):
        return store.draft("admin", "intervals", {}, store.revision(), "eol regression", files)

    def save(self, store, before_text, after_text, relative=REL):
        change = self.draft(store, self.entries((relative, before_text, after_text)))
        store.approve(change["id"], "approver", "reviewed")
        return store.apply(change["id"], "admin", "apply now", lambda _: None)


class TestWrittenBytes(Harness):
    def test_only_the_edited_line_changes_for_every_newline_style(self):
        for name, data in STYLES.items():
            with self.subTest(style=name):
                _, target, store = self.repo_with(data)
                before = normalized(data)
                after = before.replace("interval: 10", "interval: 15")
                self.save(store, before, after)
                expected = data.replace(b"interval: 10", b"interval: 15")
                self.assertEqual(target.read_bytes(), expected)

    def test_newline_counts_and_trailing_byte_are_unchanged(self):
        for name, data in STYLES.items():
            with self.subTest(style=name):
                _, target, store = self.repo_with(data)
                before = normalized(data)
                self.save(store, before, before.replace("interval: 10", "interval: 15"))
                written = target.read_bytes()
                self.assertEqual(written.count(b"\r\n"), data.count(b"\r\n"))
                self.assertEqual(written.count(b"\n"), data.count(b"\n"))
                self.assertEqual(written.count(b"\r"), data.count(b"\r"))
                self.assertEqual(written[-1:], data[-1:])

    def test_console_still_reads_the_value_it_saved(self):
        for name, data in STYLES.items():
            with self.subTest(style=name):
                _, target, store = self.repo_with(data)
                before = normalized(data)
                after = before.replace("interval: 10", "interval: 15")
                self.save(store, before, after)
                self.assertEqual(Col.read_text(target), after)
                self.assertEqual(Col.sha256_text(Col.read_text(target)),
                                 hashlib.sha256(after.encode("utf-8")).hexdigest())

    def test_added_line_keeps_a_single_style_file(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        self.save(store, before, before + "# appended by the console\n")
        self.assertEqual(target.read_bytes(), CRLF + b"# appended by the console\r\n")

    def test_removed_line_keeps_a_single_style_file(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        self.save(store, before, before.replace("    unit: minutes\n", ""))
        self.assertEqual(target.read_bytes(), CRLF.replace(b"    unit: minutes\r\n", b""))

    def test_new_file_is_written_as_submitted(self):
        repo, _, store = self.repo_with(CRLF)
        self.save(store, None, "a: 1\nb: 2\n", relative="custom-metrics/new-file.yaml")
        self.assertEqual((repo / "custom-metrics/new-file.yaml").read_bytes(), b"a: 1\nb: 2\n")

    def test_journal_records_the_original_bytes(self):
        _, _, store = self.repo_with(MIXED)
        before = normalized(MIXED)
        change = self.draft(store, self.entries(
            (REL, before, before.replace("interval: 10", "interval: 15"))))
        entry = store.get(change["id"])["files"][0]
        self.assertEqual(entry["before_raw_sha256"], hashlib.sha256(MIXED).hexdigest())
        self.assertEqual(entry["before_newlines"], "LCLCLCL")


class TestUnprovablePreservationIsRefused(Harness):
    """개행이 섞인 파일에서 줄 수가 바뀌면 보존을 증명할 수 없으므로 저장을 거부한다."""

    def test_mixed_newlines_with_an_added_line_is_refused_at_draft(self):
        _, target, store = self.repo_with(MIXED)
        before = normalized(MIXED)
        with self.assertRaises(ConsoleError) as caught:
            self.draft(store, self.entries((REL, before, before + "# appended\n")))
        self.assertEqual(caught.exception.code, "newline_preservation_unproven")
        self.assertEqual(target.read_bytes(), MIXED)
        self.assertEqual(store.changes(), [])

    def test_mixed_newlines_with_a_removed_line_is_refused_at_draft(self):
        _, target, store = self.repo_with(MIXED)
        before = normalized(MIXED)
        with self.assertRaises(ConsoleError) as caught:
            self.draft(store, self.entries(
                (REL, before, before.replace("    unit: minutes\n", ""))))
        self.assertEqual(caught.exception.code, "newline_preservation_unproven")
        self.assertEqual(target.read_bytes(), MIXED)

    def test_mixed_newlines_single_line_edit_is_still_allowed(self):
        _, target, store = self.repo_with(MIXED)
        before = normalized(MIXED)
        self.save(store, before, before.replace("interval: 10", "interval: 15"))
        self.assertEqual(target.read_bytes(), MIXED.replace(b"interval: 10", b"interval: 15"))


class TestReadbackAndRollback(Harness):
    @staticmethod
    def normalizing_write(path, text):
        path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))

    def test_readback_refuses_a_writer_that_normalizes_newlines(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        with patch("dbops_console.store.atomic_text", side_effect=self.normalizing_write):
            with self.assertRaises(ConsoleError) as caught:
                self.save(store, before, after)
        self.assertEqual(caught.exception.code, "recovery_required")
        self.assertEqual(store.get(store.changes()[0]["id"])["status"], "recovery_required")
        self.assertEqual(target.read_bytes().count(b"\r\n"), 0)

    def test_recover_after_a_normalizing_partial_write_is_refused_for_manual_recovery(self):
        """[승인된 정책 변경] 쓰기 성공 기록(after_raw_sha256)이 없는 정규화 부분 쓰기는
        지금 바이트가 우리 것인지 외부 것인지 저널로 가릴 수 없어 자동 복원하지 않는다.
        v4 는 이 경우 원본 바이트를 복원했다(아래 거부가 그 동작의 레드 대조다)."""
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        with patch("dbops_console.store.atomic_text", side_effect=self.normalizing_write):
            with self.assertRaises(ConsoleError):
                self.save(store, before, after)
        identifier = store.changes()[0]["id"]
        partial = target.read_bytes()
        self.assertEqual(partial, after.encode("utf-8"))
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(target.read_bytes(), partial)
        self.assertEqual(store.get(identifier)["status"], "recovery_required")

    def test_recover_restores_the_original_bytes_after_a_successful_save(self):
        for name in ("crlf", "mixed", "crlf_without_final_newline", "cr_only"):
            with self.subTest(style=name):
                data = STYLES[name]
                _, target, store = self.repo_with(data)
                before = normalized(data)
                applied = self.save(store, before,
                                    before.replace("interval: 10", "interval: 15"))
                with store.transaction() as db:
                    full = store.get(applied["id"], db)
                    full["status"] = "applying"
                    store.put(db, full)
                store.recover(applied["id"], "operator")
                self.assertEqual(target.read_bytes(), data)

    def test_recover_deletes_a_file_the_change_created(self):
        repo, _, store = self.repo_with(CRLF)
        created = "custom-metrics/created.yaml"
        applied = self.save(store, None, "a: 1\n", relative=created)
        with store.transaction() as db:
            full = store.get(applied["id"], db)
            full["status"] = "applying"
            store.put(db, full)
        store.recover(applied["id"], "operator")
        self.assertFalse((repo / created).exists())


class TestConcurrentChange(Harness):
    def test_external_content_change_after_approval_is_refused(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        external = CRLF.replace(b"interval: 1\r\n", b"interval: 2\r\n")
        target.write_bytes(external)
        with self.assertRaises(ConsoleError) as caught:
            store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(caught.exception.code, "source_changed")
        self.assertEqual(target.read_bytes(), external)

    def test_external_change_before_draft_is_refused(self):
        _, target, store = self.repo_with(CRLF)
        stale = normalized(CRLF)
        target.write_bytes(CRLF.replace(b"interval: 1\r\n", b"interval: 2\r\n"))
        with self.assertRaises(ConsoleError) as caught:
            self.draft(store, self.entries(
                (REL, stale, stale.replace("interval: 10", "interval: 15"))))
        self.assertEqual(caught.exception.code, "source_changed")

    def test_external_newline_only_change_after_approval_is_refused(self):
        """정규화된 텍스트는 같지만 개행 바이트만 바뀐 외부 변경도 거부한다(fail-closed)."""
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        target.write_bytes(LF)
        with self.assertRaises(ConsoleError) as caught:
            store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(caught.exception.code, "source_changed")
        self.assertEqual(target.read_bytes(), LF)
        self.assertEqual(store.get(change["id"])["status"], "approved")

    def test_newline_only_change_during_the_write_loop_is_refused(self):
        """첫 파일을 쓴 뒤 두 번째 파일의 개행만 바뀌어도 쓰기 직전 검사가 막는다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        real_write = Store_module.atomic_text

        def write_then_disturb(path, text):
            real_write(path, text)
            if path.name == Path(REL).name:
                (repo_root / OTHER).write_bytes(LF)

        with patch("dbops_console.store.atomic_text", side_effect=write_then_disturb):
            with self.assertRaises(ConsoleError) as caught:
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(caught.exception.code, "recovery_required")
        self.assertEqual((repo_root / OTHER).read_bytes(), LF)

    def test_newline_only_change_after_save_blocks_the_deploy(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        target.write_bytes(after.encode("utf-8"))
        with self.assertRaises(ConsoleError) as caught:
            store.begin_deploy(applied["id"], "admin", "deploy now")
        self.assertEqual(caught.exception.code, "source_changed")
        self.assertEqual(store.get(applied["id"])["live_status"], "not_applied")

    def test_untouched_save_still_allows_the_deploy(self):
        _, _, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        applied = self.save(store, before, before.replace("interval: 10", "interval: 15"))
        change = store.begin_deploy(applied["id"], "admin", "deploy now")
        self.assertEqual(change["live_status"], "deploying")


class TestServiceContract(Harness):
    """service.apply 의 재검증은 (path, before_text, after_text) 세 필드만 비교한다."""

    def test_journal_fields_do_not_break_revalidation(self):
        _, _, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        fields = ("path", "before_text", "after_text")
        rebuilt = self.entries((REL, before, after))

        def revalidate(doc):
            expected = [{k: f[k] for k in fields} for f in doc["files"]]
            actual = [{k: f[k] for k in fields} for f in rebuilt]
            self.assertEqual(actual, expected)

        store.apply(change["id"], "admin", "apply now", revalidate)

    def test_public_change_does_not_leak_journal_fields(self):
        _, _, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        change = self.draft(store, self.entries(
            (REL, before, before.replace("interval: 10", "interval: 15"))))
        self.assertNotIn("files", change)
        self.assertNotIn("before_newlines", str(change))


class TestRealConfigEndToEnd(Harness):
    """원판 custom-metrics/monitoring-config.yaml 바이트를 그대로 쓰는 실제 경로 시험."""

    def real_repo(self, convert=None):
        repo = self.root / ("real-%d" % len(list(self.root.glob("real-*"))))
        (repo / "custom-metrics").mkdir(parents=True)
        data = (REPO / REL).read_bytes()
        if convert is not None:
            data = convert(data)
        (repo / REL).write_bytes(data)
        for name in ("dbops_daily", "dbops_intervals"):
            shutil.copytree(REPO / "scripts/lib" / name, repo / "scripts/lib" / name,
                            ignore=shutil.ignore_patterns("__pycache__"))
        return repo, data, Store(repo / "state/console.sqlite3", repo)

    def run_case(self, convert=None):
        repo, data, store = self.real_repo(convert)
        current = Col.read(repo)["realtime"]
        value = 15 if current != 15 else 20
        changes = Col.build_changes(repo, {"realtime": value})
        self.assertEqual(len(changes), 1)
        self.save(store, changes[0]["before_text"], changes[0]["after_text"])
        written = (repo / REL).read_bytes()
        self.assertEqual(written.count(b"\r\n"), data.count(b"\r\n"))
        self.assertEqual(written.count(b"\n"), data.count(b"\n"))
        before_lines = data.splitlines(keepends=True)
        after_lines = written.splitlines(keepends=True)
        self.assertEqual(len(before_lines), len(after_lines))
        differing = [index for index, line in enumerate(before_lines)
                     if line != after_lines[index]]
        self.assertEqual(len(differing), 1)
        self.assertIn(b"interval", before_lines[differing[0]])
        self.assertEqual(Col.read(repo)["realtime"], value)
        return data, written

    def test_source_file_keeps_its_checkout_line_endings(self):
        # .gitattributes normalizes committed YAML to LF. The original finding used
        # a CRLF checkout, so verify the actual checkout here and construct CRLF
        # explicitly below rather than requiring one developer's checkout bytes.
        data, written = self.run_case()
        self.assertEqual(data, (REPO / REL).read_bytes())
        self.assertEqual(written.count(b"\n"), data.count(b"\n"))

    def test_crlf_config_keeps_every_crlf(self):
        data, written = self.run_case(
            lambda raw: normalized(raw).encode("utf-8").replace(b"\n", b"\r\n"))
        self.assertGreater(data.count(b"\r\n"), 0)
        self.assertEqual(written.count(b"\r\n"), data.count(b"\r\n"))
        self.assertEqual(len(written), len(data))

    def test_lf_config_stays_lf(self):
        _, written = self.run_case(lambda raw: raw.replace(b"\r\n", b"\n"))
        self.assertEqual(written.count(b"\r\n"), 0)

    def test_mixed_config_preserves_each_line_ending(self):
        def mix(raw):
            lines = raw.replace(b"\r\n", b"\n").split(b"\n")
            return b"".join(part + (b"\r\n" if index % 2 else b"\n")
                            for index, part in enumerate(lines[:-1]))
        data, written = self.run_case(mix)
        self.assertEqual(written.count(b"\r\n"), data.count(b"\r\n"))

    def test_config_without_final_newline_gains_none(self):
        _, written = self.run_case(lambda raw: raw.rstrip(b"\r\n"))
        self.assertNotEqual(written[-1:], b"\n")


class TestRepoFilesTheConsoleEdits(Harness):
    """실제 편집 대상 파일의 checkout 및 CRLF 바이트 보존."""

    def test_every_real_file_keeps_its_bytes_on_a_one_line_edit(self):
        checked = []
        for relative in REAL_CRLF_CANDIDATES:
            source = REPO / relative
            if not source.is_file():
                continue
            checked.append(relative)
            original = source.read_bytes()
            variants = {
                "checkout": original,
                "crlf": normalized(original).encode("utf-8").replace(b"\n", b"\r\n"),
            }
            for style, data in variants.items():
                with self.subTest(file=relative, style=style):
                    _, target, store = self.repo_with(data, relative=relative)
                    before = normalized(data)
                    lines = before.split("\n")
                    index = next(number for number, line in enumerate(lines)
                                 if line.strip() and not line.strip().startswith("#"))
                    after_lines = list(lines)
                    after_lines[index] = lines[index] + "  # eol regression"
                    after = "\n".join(after_lines)
                    self.save(store, before, after, relative=relative)
                    raw_lines = data.splitlines(keepends=True)
                    ending = raw_lines[index][len(lines[index].encode("utf-8")):]
                    raw_lines[index] = after_lines[index].encode("utf-8") + ending
                    self.assertEqual(target.read_bytes(), b"".join(raw_lines))
        self.assertIn(REL, checked)


class TestCustomScriptsPath(Harness):
    """custom_scripts(편집 가능한 tier 원본) 경로의 기존 동작 보존."""

    SCRIPT_REL = "custom-metrics/mysql/realtime.yaml"

    def script_repo(self):
        repo = self.root / ("scripts-%d" % len(list(self.root.glob("scripts-*"))))
        target = repo / self.SCRIPT_REL
        target.parent.mkdir(parents=True, exist_ok=True)
        data = (REPO / self.SCRIPT_REL).read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        target.write_bytes(data)
        return repo, target, data, Store(repo / "state/console.sqlite3", repo)

    def test_unchanged_content_is_still_a_no_op(self):
        repo, target, data, _ = self.script_repo()
        content = normalized(data)
        self.assertEqual(Scripts.build_changes(repo, {"path": self.SCRIPT_REL,
                                                      "content": content}), [])
        self.assertEqual(target.read_bytes(), data)

    def test_edited_content_keeps_the_file_style(self):
        repo, target, data, store = self.script_repo()
        content = normalized(data)
        edited = content + "# eol regression\n"
        changes = Scripts.build_changes(repo, {"path": self.SCRIPT_REL, "content": edited})
        self.assertEqual(len(changes), 1)
        self.save(store, changes[0]["before_text"], changes[0]["after_text"],
                  relative=self.SCRIPT_REL)
        written = target.read_bytes()
        self.assertEqual(written, data + b"# eol regression\r\n")
        self.assertEqual(Col.read_text(target), edited)


# ---------------------------------------------------------------------------
# eol-closure(v4) 추가분 — v3 후보에 남아 있던 개행 보존 구멍과 두 번 읽기 경합,
# 복구 시 raw 외부 변경 미탐지를 고정한다. 기존 시험은 한 줄도 바꾸거나 지우지 않았다.
# ---------------------------------------------------------------------------

#: str.splitlines 가 줄 경계로 보지만 파일 개행(\r\n, \n, \r)은 아닌 문자들.
SEPARATORS = {"line_separator": "\u2028", "paragraph_separator": "\u2029",
              "next_line": "\x85", "vertical_tab": "\x0b", "form_feed": "\x0c",
              "file_separator": "\x1c", "group_separator": "\x1d", "record_separator": "\x1e"}


def crlf_with(separator):
    """CRLF 파일 안에 유니코드 줄구분자가 들어 있는 경우."""
    return ("tiers:\r\n"
            "  note: a" + separator + "b\r\n"
            "    interval: 10\r\n"
            "  end: 1\r\n").encode("utf-8")


class TestFinalNewlineAddedKeepsTheFileStyle(Harness):
    """마지막 개행이 없던 파일에 개행이 생기면 원본과 같은 개행 바이트여야 한다."""

    def test_crlf_file_without_final_newline_gets_a_crlf_terminator(self):
        data = NO_FINAL_NEWLINE
        _, target, store = self.repo_with(data)
        before = normalized(data)
        self.save(store, before, before + "\n")
        self.assertEqual(target.read_bytes(), data + b"\r\n")

    def test_cr_only_file_without_final_newline_gets_a_cr_terminator(self):
        data = CR_ONLY.rstrip(b"\r")
        _, target, store = self.repo_with(data)
        before = normalized(data)
        self.save(store, before, before + "\n")
        self.assertEqual(target.read_bytes(), data + b"\r")

    def test_lf_file_without_final_newline_gets_an_lf_terminator(self):
        data = LF.rstrip(b"\n")
        _, target, store = self.repo_with(data)
        before = normalized(data)
        self.save(store, before, before + "\n")
        self.assertEqual(target.read_bytes(), data + b"\n")

    def test_mixed_file_without_final_newline_is_refused(self):
        data = MIXED.rstrip(b"\r\n")
        _, target, store = self.repo_with(data)
        before = normalized(data)
        with self.assertRaises(ConsoleError) as caught:
            self.draft(store, self.entries((REL, before, before + "\n")))
        self.assertEqual(caught.exception.code, "newline_preservation_unproven")
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(store.changes(), [])


class TestUnicodeLineSeparators(Harness):
    """유니코드 줄구분자 때문에 줄 경계가 어긋나면 개행을 임의로 바꾸지 않는다."""

    def test_single_line_edit_keeps_every_byte(self):
        for name, separator in SEPARATORS.items():
            with self.subTest(separator=name):
                data = crlf_with(separator)
                _, target, store = self.repo_with(data)
                before = normalized(data)
                self.save(store, before, before.replace("interval: 10", "interval: 15"))
                self.assertEqual(target.read_bytes(),
                                 data.replace(b"interval: 10", b"interval: 15"))

    def test_added_line_is_refused_because_line_boundaries_disagree(self):
        for name, separator in SEPARATORS.items():
            with self.subTest(separator=name):
                data = crlf_with(separator)
                _, target, store = self.repo_with(data)
                before = normalized(data)
                with self.assertRaises(ConsoleError) as caught:
                    self.draft(store, self.entries((REL, before, before + "# appended\n")))
                self.assertEqual(caught.exception.code, "newline_preservation_unproven")
                self.assertEqual(target.read_bytes(), data)


class TestCarriageReturnPayloadIsRefused(Harness):
    """CR 이 든 저장 요청은 쓰기 전에 거부한다(쓴 뒤 readback 실패로 복구 상태에 빠지지 않는다)."""

    def test_crlf_payload_is_refused_at_draft(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15").replace("\n", "\r\n")
        with self.assertRaises(ConsoleError) as caught:
            self.draft(store, self.entries((REL, before, after)))
        self.assertEqual(caught.exception.code, "newline_input_unsupported")
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.changes(), [])

    def test_lone_cr_payload_is_refused_at_draft(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("\n", "\r", 1)
        with self.assertRaises(ConsoleError) as caught:
            self.draft(store, self.entries((REL, before, after)))
        self.assertEqual(caught.exception.code, "newline_input_unsupported")
        self.assertEqual(target.read_bytes(), CRLF)

    def test_new_file_with_a_crlf_payload_is_refused(self):
        repo, _, store = self.repo_with(CRLF)
        created = "custom-metrics/created-crlf.yaml"
        with self.assertRaises(ConsoleError) as caught:
            self.draft(store, self.entries((created, None, "a: 1\r\nb: 2\r\n")))
        self.assertEqual(caught.exception.code, "newline_input_unsupported")
        self.assertFalse((repo / created).exists())
        self.assertEqual(store.changes(), [])


class TestSourceIsReadOnce(Harness):
    """정규화 비교와 raw 저널·검사가 같은 한 번의 읽기에서 나와야 한다(두 번 읽기 경합)."""

    def disturbing_read_text(self, target_name, original_bytes, replacement, calls, mutated):
        """read_text 로 읽을 때마다 기록하고, 아직 원본 상태인 파일만 외부 변경으로 바꾼다.

        쓰기 전 검사가 read_text 를 쓰면(=두 번 읽기) 그 사이에 파일이 바뀌어 저널·검사가
        어긋난다. 쓰기 뒤 readback 의 read_text 는 파일이 이미 바뀌어 있어 건드리지 않는다.
        """
        original = Path.read_text

        def spy(path, *args, **kwargs):
            text = original(path, *args, **kwargs)
            if path.name == target_name:
                calls.append(str(path))
                if path.read_bytes() == original_bytes:
                    mutated.append(str(path))
                    path.write_bytes(replacement)
            return text

        return patch.object(Path, "read_text", spy)

    def test_draft_journals_the_bytes_it_compared(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        tampered = CRLF.replace(b"interval: 1\r\n", b"interval: 2\r\n")
        calls, mutated = [], []
        with self.disturbing_read_text(Path(REL).name, CRLF, tampered, calls, mutated):
            change = self.draft(store, self.entries((REL, before, after)))
        entry = store.get(change["id"])["files"][0]
        self.assertEqual(calls, [])
        self.assertEqual(mutated, [])
        self.assertEqual(entry["before_raw_sha256"], hashlib.sha256(CRLF).hexdigest())
        self.assertEqual(target.read_bytes(), CRLF)

    def test_apply_compares_the_bytes_it_read(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        tampered = CRLF.replace(b"interval: 1\r\n", b"interval: 2\r\n")
        calls, mutated = [], []
        with self.disturbing_read_text(Path(REL).name, CRLF, tampered, calls, mutated):
            applied = store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(mutated, [])
        self.assertEqual(target.read_bytes(), CRLF.replace(b"interval: 10", b"interval: 15"))
        self.assertEqual(store.get(applied["id"])["status"], "saved_local")


class TestRecoverRefusesExternalNewlineChanges(Harness):
    """복구 전 검사는 raw 바이트까지 본다. 어긋나면 어떤 파일도 복구하지 않는다."""

    def test_untouched_source_with_externally_changed_newlines_is_refused(self):
        _, target, store = self.repo_with(CRLF, extra={OTHER: LF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        self.assertEqual(before, normalized(LF))
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        real_write = Store_module.atomic_text

        def write_first_then_fail(path, text):
            if path.name == Path(REL).name:
                real_write(path, text)
                return
            raise OSError("simulated write failure")

        with patch("dbops_console.store.atomic_text", side_effect=write_first_then_fail):
            with self.assertRaises(ConsoleError) as caught:
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(caught.exception.code, "recovery_required")
        first_written = CRLF.replace(b"interval: 10", b"interval: 15")
        self.assertEqual(target.read_bytes(), first_written)
        external = LF.replace(b"\n", b"\r\n")
        (repo_root / OTHER).write_bytes(external)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "external_change")
        self.assertEqual((repo_root / OTHER).read_bytes(), external)
        self.assertEqual(target.read_bytes(), first_written)
        self.assertEqual(store.get(change["id"])["status"], "recovery_required")

    def test_saved_file_with_externally_changed_newlines_is_refused(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        with store.transaction() as db:
            full = store.get(applied["id"], db)
            full["status"] = "applying"
            store.put(db, full)
        external = after.encode("utf-8")
        target.write_bytes(external)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(applied["id"], "operator")
        self.assertEqual(caught.exception.code, "external_change")
        self.assertEqual(target.read_bytes(), external)
        self.assertEqual(store.get(applied["id"])["status"], "applying")


class TestLegacyJournalContract(Harness):
    """후보 적용 전에 만들어진 저널(raw 해시·개행 지도 없음)의 적용 경로는 종전 동작을
    유지하고, 복구는 소유권을 증명할 수 없어 거부한다(승인된 정책 변경)."""

    def strip_new_fields(self, store, identifier):
        with store.transaction() as db:
            doc = store.get(identifier, db)
            for entry in doc["files"]:
                for key in ("before_newlines", "before_raw_sha256", "after_raw_sha256"):
                    entry.pop(key, None)
            store.put(db, doc)

    def test_apply_with_a_legacy_journal_writes_the_submitted_text(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after)))
        self.strip_new_fields(store, change["id"])
        store.approve(change["id"], "approver", "reviewed")
        applied = store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(target.read_bytes(), after.encode("utf-8"))
        self.assertEqual(store.get(applied["id"])["status"], "saved_local")

    def test_recover_with_a_legacy_journal_is_refused_for_manual_recovery(self):
        """[승인된 정책 변경] raw 해시·개행 지도가 없는 구저널은 파일 소유권을 증명할 수
        없으므로 복구를 거부하고 수동 복구로 남긴다. v4 는 종전 동작으로 복원했다."""
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after)))
        self.strip_new_fields(store, change["id"])
        store.approve(change["id"], "approver", "reviewed")
        store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.strip_new_fields(store, change["id"])
        with store.transaction() as db:
            full = store.get(change["id"], db)
            full["status"] = "applying"
            store.put(db, full)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), after.encode("utf-8"))
        self.assertEqual(store.get(change["id"])["status"], "applying")


class TestRealConfigExactBytes(Harness):
    """실제 monitoring-config.yaml interval 수정의 바이트 전수 대조."""

    def test_only_the_interval_line_bytes_change(self):
        repo, data, store = TestRealConfigEndToEnd.real_repo(self)
        raw_lines = data.splitlines(keepends=True)
        self.assertGreater(len(raw_lines), 0)
        current = Col.read(repo)["realtime"]
        value = 15 if current != 15 else 20
        changes = Col.build_changes(repo, {"realtime": value})
        self.assertEqual(len(changes), 1)
        before_text, after_text = changes[0]["before_text"], changes[0]["after_text"]
        before_lines, after_lines = before_text.split("\n"), after_text.split("\n")
        self.assertEqual(len(before_lines), len(after_lines))
        differing = [index for index, line in enumerate(before_lines)
                     if line != after_lines[index]]
        self.assertEqual(len(differing), 1)
        index = differing[0]
        self.assertIn("interval", before_lines[index])
        ending = raw_lines[index][len(before_lines[index].encode("utf-8")):]
        self.assertIn(ending, (b"\n", b"\r\n", b"\r", b""))
        self.assertEqual(raw_lines[index], before_lines[index].encode("utf-8") + ending)
        expected_lines = list(raw_lines)
        expected_lines[index] = after_lines[index].encode("utf-8") + ending
        expected = b"".join(expected_lines)
        self.save(store, before_text, after_text)
        written = (repo / REL).read_bytes()
        self.assertEqual(written, expected)
        self.assertEqual(written.count(b"\r\n"), data.count(b"\r\n"))
        self.assertEqual(written.count(b"\n"), data.count(b"\n"))
        self.assertEqual(Col.read(repo)["realtime"], value)


class TestRecoverOwnership(Harness):
    """복구는 이 변경이 만든 파일만 지우고, 복원 직전에 파일별로 한 번 더 확인한다."""

    def failed_new_file_change(self):
        repo, _, store = self.repo_with(CRLF)
        created = "custom-metrics/created-by-change.yaml"
        change = self.draft(store, self.entries((created, None, "a: 1\nb: 2\n")))
        store.approve(change["id"], "approver", "reviewed")
        with patch("dbops_console.store.atomic_text", side_effect=OSError("simulated failure")):
            with self.assertRaises(ConsoleError) as caught:
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(caught.exception.code, "recovery_required")
        self.assertFalse((repo / created).exists())
        return repo, created, store, change

    def test_recover_refuses_to_delete_a_file_it_did_not_write(self):
        repo, created, store, change = self.failed_new_file_change()
        external = b"a: 1\r\nb: 2\r\n"
        (repo / created).write_bytes(external)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "external_change")
        self.assertEqual((repo / created).read_bytes(), external)
        self.assertEqual(store.get(change["id"])["status"], "recovery_required")

    def test_recover_rechecks_each_file_before_restoring_it(self):
        """[R 정책] 두 파일 모두 쓰기 성공 기록이 있는 복구에서, 첫 파일을 복원하는 사이에
        둘째가 외부에서 바뀌면 둘째는 복원하지 않고 멈춘다. 파일별 재검사는 증명된 복구
        경로에서만 의미가 있다(증명이 없는 파일은 사전검사에서 전체가 거부된다)."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        store.apply(change["id"], "admin", "apply now", lambda _: None)
        saved = CRLF.replace(b"interval: 10", b"interval: 15")
        self.assertEqual(target.read_bytes(), saved)
        self.assertEqual((repo_root / OTHER).read_bytes(), saved)
        with store.transaction() as db:
            doc = store.get(change["id"], db)
            doc["status"] = "applying"
            store.put(db, doc)
        real_write = Store_module.atomic_text

        def restore_then_disturb(path, text):
            real_write(path, text)
            if path.name == Path(REL).name:
                (repo_root / OTHER).write_bytes(LF)

        with patch("dbops_console.store.atomic_text", side_effect=restore_then_disturb):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "external_change")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual((repo_root / OTHER).read_bytes(), LF)
        self.assertEqual(store.get(change["id"])["status"], "applying")


# ---------------------------------------------------------------------------
# eol-safe-recovery(v5) 추가분 — 복구가 "이 변경이 쓴 그 파일"임을 저널로 증명하지 못하면
# 쓰지도 지우지도 않는다. 증명이 되는 정상 복구는 그대로 유지한다.
# ---------------------------------------------------------------------------

import os  # noqa: E402

NEW_FILE = "custom-metrics/created-by-change.yaml"
NEW_BODY = "a: 1\nb: 2\n"


class RecoveryHarness(Harness):
    def created_then_applying(self):
        """새 파일을 정상 저장한 뒤 복구 대상 상태로 돌린다(쓰기 성공 기록 있음)."""
        repo, _, store = self.repo_with(CRLF)
        applied = self.save(store, None, NEW_BODY, relative=NEW_FILE)
        with store.transaction() as db:
            full = store.get(applied["id"], db)
            full["status"] = "applying"
            store.put(db, full)
        return repo, repo / NEW_FILE, store, applied["id"]

    def failed_new_file(self):
        """새 파일 쓰기가 실패해 recovery_required 로 떨어진 상태(성공 기록 없음)."""
        repo, _, store = self.repo_with(CRLF)
        change = self.draft(store, self.entries((NEW_FILE, None, NEW_BODY)))
        store.approve(change["id"], "approver", "reviewed")
        with patch("dbops_console.store.atomic_text", side_effect=OSError("simulated failure")):
            with self.assertRaises(ConsoleError) as caught:
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(caught.exception.code, "recovery_required")
        self.assertFalse((repo / NEW_FILE).exists())
        return repo, repo / NEW_FILE, store, change["id"]

    def set_status(self, store, identifier, status):
        with store.transaction() as db:
            doc = store.get(identifier, db)
            doc["status"] = status
            store.put(db, doc)


class TestWriteSuccessIsJournalled(RecoveryHarness):
    """쓰기 성공 직후의 파일 식별자를 저널에 남긴다(복구 소유권 판별 근거)."""

    def test_journal_records_the_written_file_identity(self):
        _, target, store, identifier = self.created_then_applying()
        identity = store.get(identifier)["files"][0]["after_identity"]
        info = target.stat()
        self.assertEqual(identity, {"dev": info.st_dev, "ino": info.st_ino,
                                    "size": info.st_size, "mtime_ns": info.st_mtime_ns})

    def test_identity_is_not_exposed_in_the_public_change(self):
        _, _, store, identifier = self.created_then_applying()
        self.assertNotIn("after_identity", str(store.changes()))
        self.assertNotIn("files", store.public(store.get(identifier)))


class TestNewFileDeletionNeedsProof(RecoveryHarness):
    """신규 파일 삭제는 바이트 일치 + 식별자 일치가 모두 증명될 때만 한다."""

    def test_the_file_this_change_wrote_is_still_deleted(self):
        _, target, store, identifier = self.created_then_applying()
        store.recover(identifier, "operator")
        self.assertFalse(target.exists())
        self.assertEqual(store.get(identifier)["status"], "recovered")

    def test_identical_bytes_recreated_externally_are_not_deleted(self):
        repo, target, store, identifier = self.created_then_applying()
        data = target.read_bytes()
        recorded = store.get(identifier)["files"][0]["after_identity"]
        spare = repo / "custom-metrics/identical-copy.tmp"
        spare.write_bytes(data)
        os.replace(spare, target)
        current = target.stat()
        self.assertEqual(target.read_bytes(), data)
        self.assertNotEqual((current.st_dev, current.st_ino),
                            (recorded["dev"], recorded["ino"]))
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_identical_bytes_rewritten_in_place_are_not_deleted(self):
        _, target, store, identifier = self.created_then_applying()
        data = target.read_bytes()
        recorded = store.get(identifier)["files"][0]["after_identity"]
        with open(target, "wb") as handle:
            handle.write(data)
        stamp = recorded["mtime_ns"] + 2_000_000_000
        os.utime(target, ns=(stamp, stamp))
        self.assertNotEqual(target.stat().st_mtime_ns, recorded["mtime_ns"])
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), data)

    def test_a_failed_write_cannot_prove_ownership_of_exact_bytes(self):
        """쓰기가 실패한 경로에서는 외부가 같은 바이트로 만든 파일을 구분할 근거가 없다.

        v4 는 바이트만 같으면 지웠다. v5 는 성공 기록이 없으므로 지우지 않는다.
        """
        _, target, store, identifier = self.failed_new_file()
        target.write_bytes(NEW_BODY.encode("utf-8"))
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), NEW_BODY.encode("utf-8"))
        self.assertEqual(store.get(identifier)["status"], "recovery_required")

    def test_a_missing_file_after_a_failed_write_is_manual_recovery(self):
        """[R 승인된 정책 변경] 파일이 아예 없어도 '만들지 않음' 과 '만든 뒤 외부 삭제' 를
        현재 저널로 구분할 수 없으므로 자동 종결하지 않는다(종전: recovered)."""
        _, target, store, identifier = self.failed_new_file()
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("recover must not write")):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(target.exists())
        self.assertEqual(store.get(identifier)["status"], "recovery_required")

    def test_identity_without_matching_bytes_is_still_an_external_change(self):
        _, target, store, identifier = self.created_then_applying()
        external = b"a: 1\r\nb: 2\r\n"
        with open(target, "wb") as handle:
            handle.write(external)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "external_change")
        self.assertEqual(target.read_bytes(), external)


class TestRestoreNeedsSuccessEvidence(RecoveryHarness):
    """복원도 '지금 바이트가 우리 것' 이라는 기록이 있을 때만 한다."""

    def test_untouched_files_are_held_for_manual_recovery(self):
        """[R 승인된 정책 변경] 첫 쓰기 전에 중단되어 두 파일이 모두 원본 바이트인 경우,
        쓰기 성공 기록이 없으므로 '쓰지 않았다' 로 추정하지 않고 거부한다. 쓰기는 0 이고
        두 파일과 상태가 그대로 남는다(종전: 무쓰기 keep 으로 recovered)."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        with patch("dbops_console.store.atomic_text", side_effect=OSError("simulated failure")):
            with self.assertRaises(ConsoleError):
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("recover must not write")):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual((repo_root / OTHER).read_bytes(), CRLF)
        self.assertEqual(store.get(change["id"])["status"], "recovery_required")

    def test_a_partly_written_change_is_held_for_manual_recovery(self):
        """[R 승인된 정책 변경] 첫 파일은 쓰기 성공 기록이 있어 복원할 수 있지만 손대지 않은
        둘째는 증명이 없다. 사전검사에서 전체가 거부되어 쓰기는 0 이고, 첫 파일은 저장된
        바이트로 남는다(종전: 둘 다 복원하고 recovered). 승인된 수동확인 비용이다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        real_write = Store_module.atomic_text

        def write_first_then_fail(path, text):
            if path.name == Path(REL).name:
                real_write(path, text)
                return
            raise OSError("simulated write failure")

        with patch("dbops_console.store.atomic_text", side_effect=write_first_then_fail):
            with self.assertRaises(ConsoleError):
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        saved = CRLF.replace(b"interval: 10", b"interval: 15")
        self.assertEqual(target.read_bytes(), saved)
        entries = store.get(change["id"])["files"]
        self.assertTrue(entries[0]["after_raw_sha256"])
        self.assertIsNone(entries[1].get("after_raw_sha256"))
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("precheck must refuse before any write")):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), saved)
        self.assertEqual((repo_root / OTHER).read_bytes(), CRLF)
        self.assertEqual(store.get(change["id"])["status"], "recovery_required")

    def test_recover_without_a_newline_map_is_refused(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        written = target.read_bytes()
        with store.transaction() as db:
            doc = store.get(applied["id"], db)
            doc["files"][0].pop("before_newlines", None)
            doc["status"] = "applying"
            store.put(db, doc)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(applied["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), written)
        self.assertEqual(store.get(applied["id"])["status"], "applying")

    def test_recover_without_the_recorded_identity_is_refused_for_a_created_file(self):
        """v4 가 만든 저널처럼 식별자만 없는 기록은 삭제 근거로 쓰지 않는다."""
        _, target, store, identifier = self.created_then_applying()
        data = target.read_bytes()
        with store.transaction() as db:
            doc = store.get(identifier, db)
            doc["files"][0].pop("after_identity", None)
            store.put(db, doc)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), data)

    def test_refusal_stops_before_touching_any_other_file(self):
        """한 파일이라도 증명되지 않으면 사전검사에서 멈추고 다른 파일도 건드리지 않는다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        store.apply(change["id"], "admin", "apply now", lambda _: None)
        saved = target.read_bytes()
        with store.transaction() as db:
            doc = store.get(change["id"], db)
            doc["files"][1].pop("after_raw_sha256", None)
            doc["status"] = "applying"
            store.put(db, doc)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), saved)
        self.assertEqual((repo_root / OTHER).read_bytes(), saved)
        self.assertEqual(store.get(change["id"])["status"], "applying")

# ---------------------------------------------------------------------------
# v6 추가분 — 기존 파일도 삭제와 같은 수준의 소유권 증명을 요구하고, 이미 원본 바이트인
# 파일은 쓰지 않는다(no-op). 원본 파일이 사라진 경우는 수동 보류로 남긴다.
# ---------------------------------------------------------------------------


class TestExistingFileRestoreNeedsIdentity(RecoveryHarness):
    """기존 파일 복원도 raw 해시 + 쓰기 성공 시점 식별자 둘 다 일치해야 한다."""

    def saved_then_applying(self, data=CRLF):
        repo, target, store = self.repo_with(data)
        before = normalized(data)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        self.set_status(store, applied["id"], "applying")
        return repo, target, store, applied["id"], data

    def test_a_file_we_wrote_is_still_restored(self):
        _, target, store, identifier, data = self.saved_then_applying()
        store.recover(identifier, "operator")
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(store.get(identifier)["status"], "recovered")

    def test_identical_bytes_replaced_externally_are_not_overwritten(self):
        repo, target, store, identifier, _ = self.saved_then_applying()
        written = target.read_bytes()
        recorded = store.get(identifier)["files"][0]["after_identity"]
        spare = repo / "custom-metrics/identical-save.tmp"
        spare.write_bytes(written)
        os.replace(spare, target)
        current = target.stat()
        self.assertEqual(target.read_bytes(), written)
        self.assertNotEqual((current.st_dev, current.st_ino),
                            (recorded["dev"], recorded["ino"]))
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(target.read_bytes(), written)
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_identical_bytes_rewritten_in_place_are_not_overwritten(self):
        _, target, store, identifier, _ = self.saved_then_applying()
        written = target.read_bytes()
        recorded = store.get(identifier)["files"][0]["after_identity"]
        with open(target, "wb") as handle:
            handle.write(written)
        stamp = recorded["mtime_ns"] + 2_000_000_000
        os.utime(target, ns=(stamp, stamp))
        self.assertNotEqual(target.stat().st_mtime_ns, recorded["mtime_ns"])
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), written)

    def test_a_journal_without_the_identity_does_not_overwrite(self):
        """v4·v5 가 만든 저널처럼 식별자만 없는 기록은 덮어쓰기 근거로 쓰지 않는다."""
        _, target, store, identifier, _ = self.saved_then_applying()
        written = target.read_bytes()
        with store.transaction() as db:
            doc = store.get(identifier, db)
            doc["files"][0].pop("after_identity", None)
            store.put(db, doc)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), written)
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_a_legacy_journal_does_not_overwrite_either(self):
        _, target, store, identifier, _ = self.saved_then_applying()
        written = target.read_bytes()
        with store.transaction() as db:
            doc = store.get(identifier, db)
            for key in ("before_newlines", "before_raw_sha256", "after_raw_sha256",
                        "after_identity"):
                doc["files"][0].pop(key, None)
            store.put(db, doc)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), written)


class TestProvenNoWriteKeepOnly(RecoveryHarness):
    """무쓰기 keep 은 before==after 저장이 증명될 때만 허용한다. 그 밖의 '이미 원본 바이트'
    는 쓰지도 지우지도 않고 수동 복구로 남긴다(승인된 R 정책)."""

    def no_write(self, store, identifier):
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("recover must not write")):
            store.recover(identifier, "operator")

    def refused_without_writing(self, store, identifier):
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("recover must not write")):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        return caught.exception

    def unchanged_save(self, data=CRLF):
        """before==after 저장 — 무쓰기 keep 을 증명할 수 있는 유일한 경로."""
        repo, target, store = self.repo_with(data)
        before = normalized(data)
        applied = self.save(store, before, before)
        self.set_status(store, applied["id"], "applying")
        return repo, target, store, applied["id"]

    def test_a_proven_before_equals_after_save_is_kept_without_writing(self):
        _, target, store, identifier = self.unchanged_save()
        entry = store.get(identifier)["files"][0]
        self.assertEqual(entry["after_raw_sha256"], entry["before_raw_sha256"])
        self.no_write(store, identifier)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(identifier)["status"], "recovered")

    def test_every_style_keeps_its_bytes_on_a_proven_keep(self):
        for name in ("crlf", "mixed", "crlf_without_final_newline", "cr_only"):
            with self.subTest(style=name):
                data = STYLES[name]
                _, target, store, identifier = self.unchanged_save(data)
                self.no_write(store, identifier)
                self.assertEqual(target.read_bytes(), data)
                self.assertEqual(store.get(identifier)["status"], "recovered")

    def test_externally_restored_original_bytes_are_manual_recovery(self):
        """[R 승인된 정책 변경] 저장 뒤 외부가 원본 바이트로 되돌린 파일은 지금 상태가 이
        변경의 결과임을 증명할 수 없다(종전: 무쓰기 keep 으로 recovered)."""
        repo, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        self.set_status(store, applied["id"], "applying")
        spare = repo / "custom-metrics/original-again.tmp"
        spare.write_bytes(CRLF)
        os.replace(spare, target)
        self.refused_without_writing(store, applied["id"])
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(applied["id"])["status"], "applying")

    def test_a_missing_write_record_is_not_read_as_not_written(self):
        """기록이 없다는 사실을 '쓰지 않았다' 로 추정하지 않는다."""
        _, target, store, identifier = self.unchanged_save()
        with store.transaction() as db:
            doc = store.get(identifier, db)
            doc["files"][0].pop("after_raw_sha256", None)
            store.put(db, doc)
        self.refused_without_writing(store, identifier)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_a_keep_needs_the_recorded_identity(self):
        """식별자 기록이 없는 구저널은 before==after 저장이어도 keep 하지 않는다."""
        _, target, store, identifier = self.unchanged_save()
        with store.transaction() as db:
            doc = store.get(identifier, db)
            doc["files"][0].pop("after_identity", None)
            store.put(db, doc)
        self.refused_without_writing(store, identifier)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_a_replaced_file_with_identical_original_bytes_is_not_kept(self):
        """바이트가 원본과 같아도 외부가 교체해 식별자가 다르면 증명되지 않는다."""
        repo, target, store, identifier = self.unchanged_save()
        recorded = store.get(identifier)["files"][0]["after_identity"]
        spare = repo / "custom-metrics/identical-original.tmp"
        spare.write_bytes(CRLF)
        os.replace(spare, target)
        current = target.stat()
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertNotEqual((current.st_dev, current.st_ino),
                            (recorded["dev"], recorded["ino"]))
        self.refused_without_writing(store, identifier)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_an_inconsistent_original_hash_is_not_kept(self):
        """저널의 원본 raw 해시가 재현한 원본과 어긋나면 keep 근거로 쓰지 않는다."""
        _, target, store, identifier = self.unchanged_save()
        with store.transaction() as db:
            doc = store.get(identifier, db)
            doc["files"][0]["before_raw_sha256"] = "0" * 64
            store.put(db, doc)
        self.refused_without_writing(store, identifier)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_an_absent_created_file_is_manual_recovery(self):
        """[R 승인된 정책 변경] 신규 파일이 이미 없는 경우도 수동 복구로 남긴다."""
        _, target, store, identifier = self.created_then_applying()
        target.unlink()
        self.refused_without_writing(store, identifier)
        self.assertFalse(target.exists())
        self.assertEqual(store.get(identifier)["status"], "applying")

    def test_a_multi_file_all_keep_change_is_refused_without_writing(self):
        """모든 파일이 원본 바이트여도 증명이 없으면 전체가 거부되고 쓰기는 0 이다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        with patch("dbops_console.store.atomic_text", side_effect=OSError("simulated failure")):
            with self.assertRaises(ConsoleError):
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.refused_without_writing(store, change["id"])
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual((repo_root / OTHER).read_bytes(), CRLF)
        self.assertEqual(store.get(change["id"])["status"], "recovery_required")

    def test_a_multi_file_before_equals_after_change_is_kept(self):
        """두 파일 모두 before==after 저장이면 증명되므로 쓰기 없이 정상 종료한다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        change = self.draft(store, self.entries((REL, before, before), (OTHER, before, before)))
        store.approve(change["id"], "approver", "reviewed")
        store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.set_status(store, change["id"], "applying")
        self.no_write(store, change["id"])
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual((repo_root / OTHER).read_bytes(), CRLF)
        self.assertEqual(store.get(change["id"])["status"], "recovered")


class TestMissingOriginalIsHeldForManualRecovery(RecoveryHarness):
    """원래 있던 파일이 사라졌으면 다시 만들지 않고 수동 검토로 남긴다."""

    def test_a_deleted_source_file_is_not_recreated(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        self.set_status(store, applied["id"], "applying")
        target.unlink()
        with self.assertRaises(ConsoleError) as caught:
            store.recover(applied["id"], "operator")
        self.assertEqual(caught.exception.code, "external_change")
        self.assertFalse(target.exists())
        self.assertEqual(store.get(applied["id"])["status"], "applying")


class TestRecoverIsRepeatableAndRechecks(RecoveryHarness):
    """거부는 반복해도 같고, 파일별 재검사는 두 번째 시도에서도 돈다."""

    def test_a_refusal_repeats_without_touching_files(self):
        """식별자가 어긋난 파일은 몇 번 불러도 거부이며 상태·바이트가 그대로다.

        식별자는 되돌릴 수 없으므로 이 변경은 끝까지 수동 복구로 남는다(의도된 결과).
        """
        repo, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        self.set_status(store, applied["id"], "applying")
        written = target.read_bytes()
        spare = repo / "custom-metrics/identical-twice.tmp"
        spare.write_bytes(written)
        os.replace(spare, target)
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                with self.assertRaises(ConsoleError) as caught:
                    store.recover(applied["id"], "operator")
                self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
                self.assertEqual(target.read_bytes(), written)
                self.assertEqual(store.get(applied["id"])["status"], "applying")

    def test_recover_after_a_successful_recover_is_refused_as_invalid_state(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        applied = self.save(store, before, after)
        self.set_status(store, applied["id"], "applying")
        store.recover(applied["id"], "operator")
        self.assertEqual(target.read_bytes(), CRLF)
        with self.assertRaises(ConsoleError) as caught:
            store.recover(applied["id"], "operator")
        self.assertEqual(caught.exception.code, "invalid_state")
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(applied["id"])["status"], "recovered")

    def test_a_restored_second_file_still_cannot_be_proven(self):
        """[R 승인된 정책 변경] 쓰기 성공 기록이 없는 파일을 기록된 원본 바이트로 되돌려도
        다음 시도 역시 증명이 없어 거부된다. 이 변경은 끝까지 수동 복구로 남는다(종전: 두
        번째 시도에서 복구 완료). 승인된 거부 비용을 드러내는 시험이다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        real_write = Store_module.atomic_text

        def write_first_then_fail(path, text):
            if path.name == Path(REL).name:
                real_write(path, text)
                return
            raise OSError("simulated write failure")

        with patch("dbops_console.store.atomic_text", side_effect=write_first_then_fail):
            with self.assertRaises(ConsoleError):
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        first_written = CRLF.replace(b"interval: 10", b"interval: 15")
        with open(repo_root / OTHER, "wb") as handle:
            handle.write(LF)
        expected = {1: "external_change", 2: "recovery_ownership_unproven"}
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                if attempt == 2:
                    with open(repo_root / OTHER, "wb") as handle:
                        handle.write(CRLF)
                with patch("dbops_console.store.atomic_text",
                           side_effect=AssertionError("precheck must refuse before any write")):
                    with self.assertRaises(ConsoleError) as caught:
                        store.recover(change["id"], "operator")
                self.assertEqual(caught.exception.code, expected[attempt])
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(target.read_bytes(), first_written)
                self.assertEqual(store.get(change["id"])["status"], "recovery_required")
        self.assertEqual((repo_root / OTHER).read_bytes(), CRLF)

    def test_multi_file_precheck_refuses_before_any_write(self):
        """두 파일 모두 우리가 썼지만 둘째의 식별자가 어긋나면 첫째도 복원하지 않는다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        store.apply(change["id"], "admin", "apply now", lambda _: None)
        saved = target.read_bytes()
        recorded = store.get(change["id"])["files"][1]["after_identity"]
        stamp = recorded["mtime_ns"] + 2_000_000_000
        os.utime(repo_root / OTHER, ns=(stamp, stamp))
        self.set_status(store, change["id"], "applying")
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("precheck must refuse before any write")):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), saved)
        self.assertEqual((repo_root / OTHER).read_bytes(), saved)
        self.assertEqual(store.get(change["id"])["status"], "applying")

# ---------------------------------------------------------------------------
# 승인된 R 정책 추가분 — 이력(쓰기 성공 기록 + 식별자)을 증명하지 못하면 '원본과 동일' 이나
# '이미 없음' 상태여도 409 recovery_ownership_unproven 으로 멈추고 파일·상태를 보존한다.
# 다중 파일은 사전검사에서 하나만 실패해도 전체가 무변경이다. 저널 필드·API 는 늘리지 않는다.
# ---------------------------------------------------------------------------


class TestApprovedManualRecoveryCost(RecoveryHarness):
    """승인된 수동확인 비용(정상 첫쓰기 전 중단, 일부 복원 후 재시도)을 시험으로 고정한다."""

    def test_an_interruption_before_the_first_write_is_manual_recovery(self):
        _, target, store = self.repo_with(CRLF)
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        with patch("dbops_console.store.atomic_text", side_effect=OSError("simulated failure")):
            with self.assertRaises(ConsoleError):
                store.apply(change["id"], "admin", "apply now", lambda _: None)
        self.assertEqual(target.read_bytes(), CRLF)
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("recover must not write")):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual(store.get(change["id"])["status"], "recovery_required")

    def test_a_retry_after_a_partial_restore_is_manual_recovery(self):
        """복원이 한 파일만 끝난 뒤의 재시도는, 이미 원본이 된 그 파일을 증명할 수 없어
        거부된다. 승인된 '일부 재시도 수동확인' 비용의 근거다."""
        _, target, store = self.repo_with(CRLF, extra={OTHER: CRLF})
        repo_root = target.parent.parent
        before = normalized(CRLF)
        after = before.replace("interval: 10", "interval: 15")
        change = self.draft(store, self.entries((REL, before, after), (OTHER, before, after)))
        store.approve(change["id"], "approver", "reviewed")
        store.apply(change["id"], "admin", "apply now", lambda _: None)
        saved = CRLF.replace(b"interval: 10", b"interval: 15")
        self.set_status(store, change["id"], "applying")
        real_write = Store_module.atomic_text

        def restore_first_then_fail(path, text):
            if path.name == Path(REL).name:
                real_write(path, text)
                return
            raise OSError("simulated restore failure")

        with patch("dbops_console.store.atomic_text", side_effect=restore_first_then_fail):
            with self.assertRaises(OSError):
                store.recover(change["id"], "operator")
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual((repo_root / OTHER).read_bytes(), saved)
        with patch("dbops_console.store.atomic_text",
                   side_effect=AssertionError("precheck must refuse before any write")):
            with self.assertRaises(ConsoleError) as caught:
                store.recover(change["id"], "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(target.read_bytes(), CRLF)
        self.assertEqual((repo_root / OTHER).read_bytes(), saved)
        self.assertEqual(store.get(change["id"])["status"], "applying")


class TestApprovedPolicyKeepsTheJournalAndApiSurface(RecoveryHarness):
    """정책 보수화는 저널 필드·공개 API 표면을 늘리지 않는다."""

    ENTRY_KEYS = {"path", "before_text", "after_text", "before_newlines", "before_sha256",
                  "after_sha256", "before_raw_sha256", "after_raw_sha256", "after_identity"}

    def test_no_new_journal_fields_are_introduced(self):
        _, _, store, identifier = self.created_then_applying()
        entry = store.get(identifier)["files"][0]
        self.assertTrue(set(entry) <= self.ENTRY_KEYS,
                        "unexpected journal fields: %s" % sorted(set(entry) - self.ENTRY_KEYS))
        self.assertNotIn("before_identity", str(store.get(identifier)))

    def test_the_public_change_still_hides_file_details(self):
        _, _, store, identifier = self.created_then_applying()
        self.assertNotIn("files", store.public(store.get(identifier)))
        self.assertNotIn("after_identity", str(store.changes()))

    def test_the_refusal_code_and_status_are_unchanged(self):
        """새 오류코드를 만들지 않고 기존 recovery_ownership_unproven(409) 하나만 쓴다."""
        _, target, store, identifier = self.failed_new_file()
        with self.assertRaises(ConsoleError) as caught:
            store.recover(identifier, "operator")
        self.assertEqual(caught.exception.code, "recovery_ownership_unproven")
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
