import test from "node:test";
import assert from "node:assert/strict";
import { makeTranslator } from "../src/i18n-display.js";

const translate = makeTranslator({
  "적용 확인 필요": "needs applying",
  "보안 그룹 {0}개": "{0} security groups",
  "기본 {0}": "default {0}",
  "{0}: 아직 설치하지 않았습니다.": "{0}: not installed yet.",
  "상태 확인·지금 동기화를 실행합니다.": "Runs a status check or a sync now.",
  "기본 배포에 포함됩니다.": "Included in the base deployment.",
  "{0} 실패": "{0} failed",
  "DB 등록 {0} 실패": "DB registration {0} failed",
  "대상 계정 조회": "Target account lookup",
  "{0} 계정의 {1} 를 {0} 에서 찾지 못했습니다": "Could not find {1} of account {0} in {0}",
  "{0}: {1}": "never used: a frame with no Korean of its own fits anything",
  "구성 파일을 조회·변경합니다. 모든 클러스터에 자동 적용하지 않습니다.": "Reads and changes the configuration files. They are not applied to all clusters automatically.",
  "보안 그룹 {0}개{1}": "{0} security groups{1}",
  ", VPC 피어링": ", VPC peering",
  "· 적용 기록 있음": "· apply record exists",
  "켜기 선택": "On selected",
  "{0} · 다시 배포하면 적용됩니다": "{0} · takes effect when you redeploy",
  "AI 조사가 지원하지 않는 엔진입니다 ({label}).": "This engine is not supported by AI investigation ({label}).",
  "확인된 대상 %d건의 up가 신선합니다 (%s).": "up is fresh for %d confirmed targets (%s).",
}, { "저장된 설정 적용": "Apply saved settings", "적용 확인 필요": "a later dictionary does not replace an earlier one" });

test("a sentence is looked up as it is, with the spaces around it kept", () => {
  assert.equal(translate("적용 확인 필요"), "needs applying");
  assert.equal(translate("  적용 확인 필요\n"), "  needs applying\n");
  assert.equal(translate("저장된 설정 적용"), "Apply saved settings");
  assert.equal(translate("already English"), "already English");
  assert.equal(translate("사전에 없는 글"), "사전에 없는 글");
  assert.equal(translate(undefined), undefined);
});

test("values go back into their places, and a value that is a sentence is translated too", () => {
  assert.equal(translate("보안 그룹 3개"), "3 security groups");
  assert.equal(translate("db-monitoring-eks: 아직 설치하지 않았습니다."), "db-monitoring-eks: not installed yet.");
  assert.equal(translate("대상 계정 조회 실패"), "Target account lookup failed");
  assert.equal(translate("DB 등록 labdb-pg 실패"), "DB registration labdb-pg failed");      // the more specific sentence wins
  assert.equal(translate("a 계정의 b 를 a 에서 찾지 못했습니다"), "Could not find b of account a in a");
});

test("text joined from parts is translated part by part, and the unknown parts stay", () => {
  assert.equal(translate("기본 gold · 적용 확인 필요"), "default gold · needs applying");
  assert.equal(translate("Status: 보안 그룹 0개 · 적용 확인 필요"), "Status: 0 security groups · needs applying");
  assert.equal(translate("기본 배포에 포함됩니다. 상태 확인·지금 동기화를 실행합니다."), "Included in the base deployment. Runs a status check or a sync now.");
  assert.equal(translate("모르는 문장입니다. 기본 배포에 포함됩니다."), "모르는 문장입니다. Included in the base deployment.");
  // a short frame does not swallow another sentence as its value: "기본 {0}" is not "기본 배포에 포함됩니다."
  assert.equal(translate("기본 배포에 없습니다."), "기본 배포에 없습니다.");
  // lines of a log are looked up one by one
  assert.equal(translate("대상 계정 조회\n  적용 확인 필요\nunknown 줄"), "Target account lookup\n  needs applying\nunknown 줄");
  assert.equal(translate("lab-mon (적용 확인 필요)"), "lab-mon (needs applying)");
});

test("a sentence matches when a value is empty, when its place has a name, and when it is a part joined with a mark", () => {
  // these come before the shorter "보안 그룹 {0}개" because more of the sentence is fixed
  assert.equal(translate("보안 그룹 2개, VPC 피어링"), "2 security groups, VPC peering");
  assert.equal(translate("보안 그룹 2개 · 적용 기록 있음"), "2 security groups · apply record exists");     // the part is looked up without its "· "
  assert.equal(translate("켜기 선택 · 다시 배포하면 적용됩니다 · 적용 확인 필요"), "On selected · takes effect when you redeploy · needs applying");
  assert.equal(translate("AI 조사가 지원하지 않는 엔진입니다 (Oracle)."), "This engine is not supported by AI investigation (Oracle).");
  assert.equal(translate("확인된 대상 3건의 up가 신선합니다 (5m)."), "up is fresh for 3 confirmed targets (5m).");
});

test("an entry of two sentences is found inside a longer text", () => {
  assert.equal(translate("구성 파일을 조회·변경합니다. 모든 클러스터에 자동 적용하지 않습니다. Current central permission: admin."),
    "Reads and changes the configuration files. They are not applied to all clusters automatically. Current central permission: admin.");
  assert.equal(translate("모르는 문장입니다. 구성 파일을 조회·변경합니다. 모든 클러스터에 자동 적용하지 않습니다."),
    "모르는 문장입니다. Reads and changes the configuration files. They are not applied to all clusters automatically.");
});

test("a log line written in both languages shows its English half; a short English name before Korean text is kept whole", () => {
  assert.equal(translate("[STEP] Deploying Grafana on EKS / EKS 에 Grafana 배포 중..."), "[STEP] Deploying Grafana on EKS");
  assert.equal(translate("MySQL / 모르는 설명"), "MySQL / 모르는 설명");
  assert.equal(translate("승인 / 거부"), "승인 / 거부");
});

test("a dictionary that arrives later is added, and what was looked up before is looked up again", () => {
  const later = makeTranslator({ "저장": "Save" });
  assert.equal(later("커넥션 풀 크기/타임아웃 재검토"), "커넥션 풀 크기/타임아웃 재검토");
  later.add({ "커넥션 풀 크기/타임아웃 재검토": "Review the connection pool size and timeouts", "저장": "an earlier dictionary keeps its text" });
  assert.equal(later("커넥션 풀 크기/타임아웃 재검토"), "Review the connection pool size and timeouts");
  assert.equal(later("저장"), "Save");
});

test("a log line whose colour values are empty: the blanks after the first place are not required", () => {
  const translate = makeTranslator({ "{0}  모니터링 사용자 생성 - {1}{2}": "{0}  Create monitoring user - {1}{2}", "{0}개 완료 {1}": "{0} done {1}" });
  assert.equal(translate("  모니터링 사용자 생성 - MYSQL"), "  Create monitoring user - MYSQL");
  assert.equal(translate("모니터링 사용자 생성 - MYSQL"), "Create monitoring user - MYSQL");
  assert.equal(translate("3개 완료"), "3 done");
});

test("a log line with a tag: the sentence is looked up without the tag", () => {
  const translate = makeTranslator({ "AMP mirror / AI 장애 대응용 지표 미러: 켬 (범위 {0})": "AMP mirror (metric mirror for AI incident response): on (scope {0})",
    "Daily reporting: disabled (기본). 이 플랫폼이 만든 수집기가 있으면 replicas 0 으로 둡니다.": "Daily reporting: disabled (default). If a collector created by this platform exists, it is set to replicas 0." });
  assert.equal(translate("[INFO] AMP mirror / AI 장애 대응용 지표 미러: 켬 (범위 database)"), "[INFO] AMP mirror (metric mirror for AI incident response): on (scope database)");
  assert.equal(translate("[INFO] Daily reporting: disabled (기본). 이 플랫폼이 만든 수집기가 있으면 replicas 0 으로 둡니다."),
    "[INFO] Daily reporting: disabled (default). If a collector created by this platform exists, it is set to replicas 0.");
  assert.equal(translate("[STEP] Deploying Grafana on EKS / EKS 에 Grafana 배포 중..."), "[STEP] Deploying Grafana on EKS");
});

test("a value with a bracketed part that is a sentence of its own", () => {
  const translate = makeTranslator({ "Metrics backend / 지표 백엔드: {0}{1}": "Metrics backend: {0}{1}", "(Prometheus 보관 {0}, PV {1})": "(Prometheus retention {0}, PV {1})" });
  assert.equal(translate("[INFO] Metrics backend / 지표 백엔드: eks (Prometheus 보관 15d, PV 100Gi)"), "[INFO] Metrics backend: eks (Prometheus retention 15d, PV 100Gi)");
  assert.equal(translate("[INFO] Metrics backend / 지표 백엔드: amp"), "[INFO] Metrics backend: amp");
});

test("a phrase of the dictionary that arrives with a full stop", () => {
  const translate = makeTranslator({ "설치된 애드온 없음": "No add-on installed", "이 EKS 클러스터에 먼저 설치하세요.": "Install it on this EKS cluster first." });
  assert.equal(translate("lab-mon-eks: 설치된 애드온 없음. 이 EKS 클러스터에 먼저 설치하세요."), "lab-mon-eks: No add-on installed. Install it on this EKS cluster first.");
  assert.equal(translate("설치된 애드온 없음."), "No add-on installed.");
});

test("log lines: a detail arrow, name=value, and a bilingual line that ends in brackets", () => {
  const translate = makeTranslator({ "CloudWatch 수집 mode=off — 이 설치의 YACE 수집 중지.": "CloudWatch collection mode=off — stopping YACE collection for this installation.", "미지정": "not specified",
    "AMP metrics mirror / 지표 미러 워크스페이스: {0} (별칭 {1}, 범위 {2})": "AMP metrics mirror workspace: {0} (alias {1}, scope {2})" });
  assert.equal(translate("  → CloudWatch 수집 mode=off — 이 설치의 YACE 수집 중지."), "  → CloudWatch collection mode=off — stopping YACE collection for this installation.");
  assert.equal(translate("pg queries: 62 (legacy+tier, tiers=['realtime'], optional=-, pg_version=미지정)"), "pg queries: 62 (legacy+tier, tiers=['realtime'], optional=-, pg_version=not specified)");
  assert.equal(translate("[INFO] EKS cluster ready with 3 nodes / EKS 클러스터 준비 완료 (3개 노드)"), "[INFO] EKS cluster ready with 3 nodes");
  assert.equal(translate("[INFO] AMP metrics mirror / 지표 미러 워크스페이스: ws-1 (별칭 lab, 범위 database)"), "[INFO] AMP metrics mirror workspace: ws-1 (alias lab, scope database)");
  assert.equal(translate("[INFO] Creating EKS cluster / EKS 클러스터 생성 중: lab-mon-eks"), "[INFO] Creating EKS cluster: lab-mon-eks");
});

test("a log line with a tag and a time before the sentence", () => {
  const translate = makeTranslator({ "자동 정리: {0}": "Automatic cleanup: {0}", "🔍 DB Auto-Discovery 시작": "🔍 DB auto-discovery started" });
  assert.equal(translate("[INFO] 2026-12-14 19:00:02 자동 정리: true"), "[INFO] 2026-12-14 19:00:02 Automatic cleanup: true");
  assert.equal(translate("[INFO] 2026-12-14 19:00:02 🔍 DB Auto-Discovery 시작"), "[INFO] 2026-12-14 19:00:02 🔍 DB auto-discovery started");
  assert.equal(translate("2026-12-14T19:00:02Z 자동 정리: true"), "2026-12-14T19:00:02Z Automatic cleanup: true");
});

test("a server sentence after a name the screen already wrote in English", () => {
  const translate = makeTranslator({ "최근 실행 완료: {0} · 수집기는 설치 현황에서 확인": "Last run completed: {0} · check the collectors in Installations" });
  assert.equal(translate("Status: 최근 실행 완료: db-discovery-29954585 · 수집기는 설치 현황에서 확인 · 1 DBs skipped because they have no credentials secret"),
    "Status: Last run completed: db-discovery-29954585 · check the collectors in Installations · 1 DBs skipped because they have no credentials secret");
});

test("a count of named things, a step number, and English words before a Korean phrase", () => {
  const translate = makeTranslator({ "{0} {1}개{2}": "{0}: {1}{2}", "S3 버킷 정책": "S3 bucket policy", "IAM 역할": "IAM role", "Secrets Manager 시크릿": "Secrets Manager secret",
    " (승인 기록)": " (approval records)", "사전 확인": "Preliminary check", "사용자 스키마마다 (시스템 스키마 제외)": "each user schema (excluding system schemas)" });
  assert.equal(translate("S3 버킷 정책 1개"), "S3 bucket policy: 1");
  assert.equal(translate("IAM 역할 5개"), "IAM role: 5");
  assert.equal(translate("[1/10] 사전 확인"), "[1/10] Preliminary check");
  assert.equal(translate("dbops_lab_ro: GRANT SELECT, SHOW VIEW ON 사용자 스키마마다 (시스템 스키마 제외)"), "dbops_lab_ro: GRANT SELECT, SHOW VIEW ON each user schema (excluding system schemas)");
});

test("conditions the server joined with 또는", () => {
  const translate = makeTranslator({ "직전 1시간 평균의 {0}배 이상 (현재값 ≥ {1})": "≥ {0}× the previous-hour average (current value ≥ {1})", "1 미만이면 수집 실패": "below 1 means collection failed" });
  assert.equal(translate("≥ 80 또는 직전 1시간 평균의 2.5배 이상 (현재값 ≥ 40)"), "≥ 80 or ≥ 2.5× the previous-hour average (current value ≥ 40)");
  assert.equal(translate("≥ 1,000 또는 직전 1시간 평균의 3배 이상 (현재값 ≥ 300) 또는 1 미만이면 수집 실패"), "≥ 1,000 or ≥ 3× the previous-hour average (current value ≥ 300) or below 1 means collection failed");
});

test("a sentence that starts with a value, shown after an English name: the name is not taken as the value", () => {
  const translate = makeTranslator({ "{0}개 계정의 역할·리소스 조회 검증 완료 · DB 연결은 별도 확인": "Role and resource access verified for {0} accounts · check DB connections separately",
    "SNS topic policy: EKS 백엔드는 Alertmanager 역할로 발행": "SNS topic policy: the EKS backend publishes with the Alertmanager role" });
  assert.equal(translate("Status: 1개 계정의 역할·리소스 조회 검증 완료 · DB 연결은 별도 확인"), "Status: Role and resource access verified for 1 accounts · check DB connections separately");
  assert.equal(translate("SNS topic policy: EKS 백엔드는 Alertmanager 역할로 발행"), "SNS topic policy: the EKS backend publishes with the Alertmanager role");
});

test("a script's own tag in small letters, and a value that is a short word of a command", () => {
  const translate = makeTranslator({ "Kept / 남긴 것: SLO stacks (delete yourself)": "Kept: SLO stacks (delete yourself)", "{0} {1} 수집기": "{0} {1} collectors", "(계획)": "(plan)" });
  assert.equal(translate("[app-signals] Kept / 남긴 것: SLO stacks (delete yourself)"), "[app-signals] Kept: SLO stacks (delete yourself)");
  assert.equal(translate("  (계획) aurora_mysql 수집기"), "  (plan) aurora_mysql collectors");
});
