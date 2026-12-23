"""Contracts between the unified central pages (React sources) and the API envelopes they read.

The pages are bundled by the unified console and have no browser test here, so the
envelope each page unwraps is pinned against what the service really returns.
"""
from pathlib import Path
import re
import sys
import tempfile
import unittest

CONSOLE = Path(__file__).resolve().parents[1]
ROOT = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console.service import Service  # noqa: E402
from dbops_console.store import Store  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import page_source  # noqa: E402

WEB = CONSOLE / "peer-web/src"
ADMIN = {"name": "fixture-admin", "role": "admin"}


def function_source(text, name):
    start = text.index("function %s(" % name)
    following = re.search(r"\nfunction \w+\(", text[start + 1:])
    return text[start:start + 1 + following.start()] if following else text[start:]


class CatalogPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        service = Service(ROOT, Store(Path(cls.tmp.name) / "console.sqlite3", ROOT))
        cls.response = service.activity_policies(ADMIN)
        cls.unified = page_source.read(WEB / "UnifiedCentral.jsx")

    def test_activity_policies_answer_is_an_envelope_around_the_catalog(self):
        self.assertEqual(sorted(self.response), ["data", "revision"])
        data = self.response["data"]
        # the fields ActivityPolicies.jsx requires before it shows anything
        self.assertEqual(data["status"], "ok")
        self.assertIsInstance(data["source_hash"], str)
        self.assertEqual(data["counts"]["total"], len(data["items"]))
        self.assertGreater(len(data["items"]), 0)

    def test_catalog_page_hands_the_catalog_not_the_envelope_to_the_list(self):
        catalog = function_source(self.unified, "Catalog")
        self.assertIn('useRead("/api/activity-policies")', catalog)
        self.assertIn("<ActivityPolicies data={data.data} ", catalog)
        self.assertNotIn("<ActivityPolicies data={data} ", catalog)

    def test_settings_page_unwraps_the_same_envelope(self):
        settings = page_source.read(WEB / "pages/Settings.jsx")
        self.assertIn('section==="policies"&&<ActivityPolicies data={result.data} ', settings)


class ChangeReviewPage(unittest.TestCase):
    def test_publish_panel_and_result_use_the_fields_the_service_stores(self):
        source = page_source.read(WEB / "pages/ChangeReview.jsx")
        for field in ("change.plan.publish", "publish.engines", "publish.commands", "publish.verify",
                      "change.deploy_result", "result.published_engines", "step.error_tail",
                      "config?.live_writes_enabled", "config?.publish"):
            self.assertIn(field, source, field)
        # a publish that stopped before writing anything can be run again from the page
        self.assertIn('const RETRYABLE=["not_applied","not_executed"];', source)

    def test_operating_reason_is_not_mislabeled_as_save_reason(self):
        source = page_source.read(WEB / "pages/ChangeReview.jsx")
        panel = source[source.index('change.status==="saved_local"&&change.plan?.live_supported'):]
        self.assertIn('label="운영 반영 사유"', panel)
        self.assertIn('ariaLabel="운영 반영 사유"', panel)
        self.assertNotIn('ariaLabel="저장 사유"', panel)


class NavigationTitles(unittest.TestCase):
    def test_central_menu_labels_match_page_titles_without_renaming_guide_menu(self):
        menu = page_source.read(WEB / "UnifiedCentral.jsx")
        pages = page_source.read(WEB / "pages/Settings.jsx")
        menu_labels = dict(re.findall(r'\["([a-z-]+)", "([^"\n]+)"\]', menu))
        titles = pages[pages.index('const TITLES='):pages.index('const DESCRIPTIONS=')]
        page_labels = dict(re.findall(r'"?([a-z-]+)"?:"([^"\n]+)"', titles))
        self.assertEqual(menu_labels, page_labels)
        standalone = page_source.read(WEB / "App.jsx")
        standalone_labels = {key: label for label, key in re.findall(r'text:"([^"\n]+)",href:"#/settings/([a-z-]+)"', standalone)}
        self.assertEqual(standalone_labels, page_labels)
        self.assertEqual(menu_labels["policies"], "액션별 정책")
        self.assertEqual(menu_labels["monitoring"], "DB 엔진별 모니터링")
        self.assertEqual(menu_labels["ai-thresholds"], "AI 분석 임계치")
        guide = (ROOT / "unified-console/workshop/pages/06-central.md").read_text(encoding="utf-8")
        for name in ("수집 주기", "계정 · 리전", "SNS 알림", "액션별 정책", "감시 대상 등록"):
            self.assertIn(name, guide)
            self.assertIn(name, menu_labels.values())
        for old in ("DB 엔진별 수집 주기", "커스텀 스크립트 배치", "액션 아이템별 설정", "신규 DB 감시 추가/변경"):
            self.assertNotIn(old, guide)  # 화면 제목이 메뉴 이름과 같아져 옛 제목 안내는 남기지 않는다 (ht2 #31)


class PreDeploymentNotice(unittest.TestCase):
    def test_only_unbound_and_unconnected_source_gets_informational_notice(self):
        menu = page_source.read(WEB / "UnifiedCentral.jsx")
        self.assertIn('source?.bound===false&&connection?.source==="none"', menu)
        self.assertIn('source?.bound===true&&connection?.source==="none"', menu)
        self.assertIn('기본 배포(2장)가 끝나면 연결됩니다.', menu)
        self.assertIn('headerText="자세히 보기"', menu)
        self.assertIn("기본 배포가 진행 중이라면 2장이 끝난 뒤 다시 조회하세요.", menu)
        self.assertIn("배포가 완료됐는데도 계속 연결되지 않으면 연결 상태를 확인하세요.", menu)
        self.assertIn('error ? <ReadError error={error} retry={reload} />', menu)
        self.assertIn('const waiting=source?.bound===false&&connection?.source==="none";', menu)
        self.assertNotIn('ResourceNotFoundException', menu)


class ParticipantWording(unittest.TestCase):
    def test_ai_thresholds_warn_of_separate_deployment_without_host_only_commands(self):
        from dbops_console import ai_thresholds
        notes = " ".join(ai_thresholds.NOTES)
        self.assertNotIn("deploy-trigger.sh", notes)
        self.assertNotIn("재시작 절차를 함께", notes)
        self.assertIn("10~20초", notes)
        self.assertIn("실제 연결을 확인", notes)

    def test_switch_tracks_the_unsaved_choice_until_draft_is_cleared(self):
        source = page_source.read(WEB / "pages/AiThresholds.jsx")
        self.assertIn("checked={enabledDraft??!!data.enabled}", source)
        self.assertIn("setEnabledDraft(detail.checked);draft({type:\"set_enabled\",enabled:detail.checked}", source)
        self.assertIn("if(!hasDraft)setEnabledDraft(null);", source)
        self.assertIn("setEnabledDraft(null);},[data]", source)

    def test_threshold_runtime_keeps_unparseable_timestamp_and_missing_label(self):
        source = page_source.read(WEB / "pages/AiThresholds.jsx")
        self.assertIn("const when = value => fmtRecordedTime(value, \"기록 없음\");", source)

    def test_central_recorded_times_use_local_display_without_changing_raw_audit_data(self):
        cases = {
            "UnifiedCentral.jsx": ("fmtRecordedTime(r.created_at)", "fmtRecordedTime(r.at)",
                                   "fmtRecordedTime(r.observed_at_utc, \"미확인\")", "fmtRecordedTime(data.updated_at"),
            "pages/Settings.jsx": ("fmtRecordedTime(r.created_at)", "fmtRecordedTime(r.observed_at",
                                   "fmtRecordedTime(daily.next_scheduled_utc)"),
            "pages/ChangeReview.jsx": ("fmtRecordedTime(change.deploy_finished_at)",
                                       "fmtRecordedTime(row.last_sample_at)"),
            "pages/TargetManagement.jsx": ("fmtRecordedTime(r.collection?.observed_at",
                                           "fmtRecordedTime(networkReport.checked_at,\"미확인\")"),
            "pages/ActionReports.jsx": ("fmtRecordedTime(r.opened_at)",),
            "pages/DailyReporting.jsx": ("fmtRecordedTime(install.binding.written_at)",),
        }
        for path, fields in cases.items():
            with self.subTest(path=path):
                source = page_source.read(WEB / path)
                for field in fields:
                    self.assertIn(field, source)
        self.assertNotIn("다음 실행 예정 (UTC)", page_source.read(WEB / "pages/Settings.jsx"))
        self.assertIn("<Json value={r.detail} />", page_source.read(WEB / "UnifiedCentral.jsx"))

    def test_configuration_notes_do_not_display_implementation_flags(self):
        from dbops_console import action_reports, activity_policies, daily_reporting, environment, metric_observation
        notes = " ".join([
            *activity_policies.NOTES, *daily_reporting.NOTES,
            environment.NOTE_DEPLOY, metric_observation.NOTE, metric_observation.WAIT,
        ])
        for name in ("DBOPS_ACTION_REPORT_S3", "AIOPS_ACTIVITY_POLICY_FILE", "render-daily-reporting.py",
                     "custom-metrics-propagate", "requires_redeploy", "published_pending"):
            self.assertNotIn(name, notes)
        self.assertNotIn("DBOPS_ACTION_REPORT_S3", action_reports.ActionReports(s3_uri="invalid").status()["note"])
        self.assertNotIn("AIOPS_ACTION_REPORT_S3", action_reports.ActionReports(s3_uri="s3://demo-reports/prefix/").status()["note"])

    def test_post_publish_message_cannot_claim_collection_verified(self):
        from dbops_console import publication
        self.assertIn("수집 확인 안 됨", publication.NOTE_PENDING)
        self.assertIn("다음 주기", publication.NOTE_PENDING)



if __name__ == "__main__":
    unittest.main()
