"""The two daily reporting guides are one document kept in two places."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
COPIES = ("docs/daily-reporting_ko.md", "ai-agent/docs/daily-reporting_ko.md")


class DailyReportingGuide(unittest.TestCase):
    def test_both_copies_are_identical(self):
        first, second = ((ROOT / rel).read_bytes() for rel in COPIES)
        self.assertEqual(first, second, "edit both copies together: " + " and ".join(COPIES))

    def test_the_guide_covers_install_console_mail_baseline_removal_and_workshop(self):
        text = (ROOT / COPIES[0]).read_text(encoding="utf-8")
        for needle in ("이미지 준비", "켜기", "적용", ".dbops-state/daily-reporting-binding.json",
                       "설치 기록 값으로 채우기", "기본 토픽 채우기", "설치 구성에서 가져오기",
                       "확인 메일", "다음 날짜", "기준선", "S3 버킷(스냅샷), KMS 키, SNS 기본 토픽은 지우지 않고 남깁니다",
                       "observability", "tls_ca_missing", "username"):
            self.assertIn(needle, text)
        for forbidden in ("\u2014", "\u2013", "\r"):
            self.assertNotIn(forbidden, text)

    def test_the_guide_states_what_the_merged_collector_and_cleanup_do(self):
        text = (ROOT / COPIES[0]).read_text(encoding="utf-8")
        for needle in ("평문 Secret(설치기가 만든 형식)", "Secret 값이 우선", "secret_invalid",
                       "정리 전체를 멈춥니다", "/state/daily-reporting.db",
                       "<account>.dkr.ecr.<region>.amazonaws.com/<project>/daily-reporting@sha256:"):
            self.assertIn(needle, text)
        for stale in ("Secret 만 받습니다", "명시적으로 허용해야 삭제", "수집기 쪽 변경과 함께 들어옵니다"):
            self.assertNotIn(stale, text)

    def test_the_guide_states_valkey_auth_bucket_policy_and_state_volume_rules(self):
        text = (ROOT / COPIES[0]).read_text(encoding="utf-8")
        for needle in ("Valkey 는 username 이 선택", "password 만으로 AUTH", "그 ACL 사용자로 AUTH",
                       "`password_secret_arn`·`auth_token_secret_arn`", "버킷 정책(TLS·SSE-KMS 강제)은 통째로 바꿉니다",
                       "첫 설치 뒤 바꾸지 않습니다", "PVC 를 다시 적용하지 않고", "allowVolumeExpansion",
                       "noncurrent version", "kubectl patch pvc",
                       "kubectl label pvc ai-daily-reporting-state -n db-monitoring app=ai-daily-reporting",
                       "라벨을 자동으로 붙이지 않습니다", "상태 PVC 보호에서 빠져"):
            self.assertIn(needle, text)

    def test_the_guide_states_disable_and_kms_alias_failure_handling(self):
        text = (ROOT / COPIES[0]).read_text(encoding="utf-8")
        for needle in ("설치 기록을 먼저 `enabled:false` 로 바꾸고", "끄기를 완료로 보고하지 않습니다",
                       "`<project>/collector`", "installer/.generated/daily-reporting-binding.json",
                       "다른 설치의 설치 기록은 건드리지 않습니다", "aws kms create-alias",
                       "aws kms schedule-key-deletion --pending-window-in-days 30", "aws kms cancel-key-deletion",
                       "별칭 없이 다시 적용하면 새 키를 또 만듭니다"):
            self.assertIn(needle, text)
        self.assertNotIn("수집기를 0개로 줄이고 설치 기록을 `enabled:false` 로 바꿉니다", text)


if __name__ == "__main__":
    unittest.main()
