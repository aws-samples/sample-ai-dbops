import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { isSameMetricRecovery, postcheckRows } from "../postcheck-model.js";
import { t } from "../i18n.js";

// 승인 후 조치가 실제로 효과를 냈는지: 1) 실행 전후 값(코드) 2) 계획의 성공 기준(에이전트) 3) 처음 이상이던 점검 재확인
const OUTCOME = {
  PASS: ["success", t("통과")], FAIL: ["error", t("실패")], UNKNOWN: ["info", t("판단 불가")],
  pass: ["success", t("통과")], fail: ["error", t("실패")], unclear: ["info", t("판단 불가")],
  IMPROVED: ["success", t("정상 회복")], NOT_IMPROVED: ["error", t("그대로")], INSUFFICIENT_DATA: ["info", t("데이터 없음")],
};
const VERDICT = {
  RESOLVED: ["success", t("해결 확인")], IMPROVED_UNCONFIRMED: ["warning", t("일부 개선")], NOT_IMPROVED: ["error", t("개선 안 됨")],
  EXECUTION_FAILED: ["error", t("실행 실패")], INSUFFICIENT_DATA: ["info", t("판단할 데이터 부족")],
};

function Outcome({ value }) {
  const [type, label] = OUTCOME[value] || ["info", value || "-"];
  return <StatusIndicator type={type}>{label}</StatusIndicator>;
}

export function postcheckPending(data) {
  const a = data?.approval;
  if (!a || a.state !== "DECIDED" || !(a.approved || []).length) return false;
  return !data.verify;   // Verify 가 기록되면 조치 후 확인 3단계가 모두 끝난 것
}

export default function PostCheck({ data }) {
  const v = data.verify;
  const codeChecks = (v?.action_checks || data.actioncheck?.checks || []);
  const post = v?.postcheck || {};
  if (!codeChecks.length && !v && !postcheckPending(data)) return null;

  const rows = postcheckRows(data);
  const criterionRecovered = rows.some(isSameMetricRecovery);
  const [vt, vl] = VERDICT[v?.verdict] || ["pending", t("확인 중")];

  return (
    <Container header={<Header variant="h2" description={t("승인한 조치가 실제로 효과를 냈는지 에이전트가 확인한 결과")}>{t("조치 후 확인")}</Header>}>
      <SpaceBetween size="s">
        <SpaceBetween direction="horizontal" size="s" alignItems="center">
          <StatusIndicator type={vt}>{vl}</StatusIndicator>
          {v?.verdict_basis && <Box color="text-body-secondary">{v.verdict_basis}</Box>}
        </SpaceBetween>
        {!v && <StatusIndicator type="loading">
          {codeChecks.length ? t("실행 결과 확인 완료 · 지표 재수집(60초)과 성공 기준 확인 중") : t("승인한 단계를 실행하는 중")}
        </StatusIndicator>}
        {post.summary && <Box>{post.summary}</Box>}
        {criterionRecovered && <Box color="text-body-secondary">{t("같은 지표의 재점검에서 정상 회복을 확인했습니다. 에이전트 점검은 미검증 기록이며, 최종 복구 판정과 별개입니다.")}</Box>}
        {rows.length > 0 && (
          <Table variant="embedded" items={rows} trackBy="key" wrapLines
            columnDefinitions={[
              // 짧은 열에 최소 너비를 준다. 없으면 "단계"·"계획의 성공 기준"·"정상 회복"이 두세 글자씩 끊겨 세로로 쌓였다
              { id: "step", header: t("단계"), minWidth: 70, cell: (r) => <span style={{ whiteSpace: "nowrap" }}>{r.step}</span> },
              { id: "item", header: t("확인 항목"), minWidth: 220, cell: (r) => r.item },
              { id: "expected", header: t("기대"), minWidth: 130, cell: (r) => r.expected },
              { id: "actual", header: t("실제"), minWidth: 240, cell: (r) => r.actual },
              { id: "outcome", header: t("결과"), minWidth: 110, cell: (r) => <span style={{ whiteSpace: "nowrap" }}><Outcome value={r.outcome} /></span> },
              { id: "by", header: t("확인 주체"), minWidth: 150, cell: (r) => <Box fontSize="body-s" color="text-body-secondary">{r.by}</Box> },
            ]} />
        )}
      </SpaceBetween>
    </Container>
  );
}
