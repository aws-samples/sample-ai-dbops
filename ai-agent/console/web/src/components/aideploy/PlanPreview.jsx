// 배포 미리보기: 만들어질 스택과 리소스, DB 계정과 권한, 마스터 시크릿, 네트워크·지표·승인, 스크립트가 받을 변수,
// 나중에 제거해도 남는 것. 서버가 만든 계획(GET /api/ai-deploy/plan 의 plan)을 그대로 그린다. 시크릿은 이름만 온다.
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import {
  ENGINE_TITLE, INFRA_MODE_LABEL, LABEL_MODES, STACK_TITLE, TARGET_SOURCE, operationLabel, parametersText, planLines, planNotes,
  serviceInvestigationSummary, targetKindText, targetScopeText, typedSecretNotice,
} from "../../ai-deploy-model.js";
import ActionScopeWarning from "./ActionScopeWarning.jsx";
import { t as tr } from "../../i18n.js";
import { tx as trx } from "../../i18n-jsx.js";

const list = (items, empty = "-") => ((items || []).length
  ? <ul className="md-list">{items.map((x) => <li key={x}>{x}</li>)}</ul> : <Box>{empty}</Box>);

// 조사 대상 표 (모니터링하는 DB). actions: 조치 계정을 만드는 DB 의 식별자 — 그 DB 만 "조치" 가 된다
export function MonitoredTargetsTable({ targets, excluded, actions = [] }) {
  return (
    <SpaceBetween size="s">
      <Table variant="embedded" wrapLines items={targets || []} trackBy="id" empty={tr("모니터링하는 DB 가운데 조사할 수 있는 것이 없습니다.")}
        columnDefinitions={[
          // 참고(진단만 하는 이유 등)는 이름 아래에 적는다: 열을 따로 두면 마법사의 좁은 본문에서 표가 화면 밖으로 나갔다
          { id: "name", header: tr("모니터링 이름"), minWidth: 190,
            cell: (t) => <><Box>{t.name}</Box>{t.name !== t.id && <Box variant="small" color="text-body-secondary">{t.id}</Box>}
              {(t.sources || []).includes("collector") && <Box variant="small" color="text-body-secondary">{tr("자동 발견으로 붙은 DB")}</Box>}
              {(t.warnings || []).map((note) => <Box key={note} variant="small" color="text-status-warning">{note}</Box>)}</> },
          { id: "kind", header: tr("엔진 · 종류"), width: 180, minWidth: 160,
            cell: (t) => <><Box>{targetKindText(t)}</Box>{t.engine_version && <Box variant="small" color="text-body-secondary">{t.engine_version}</Box>}</> },
          { id: "scope", header: tr("조사 방식"), width: 170, minWidth: 150, cell: (t) => targetScopeText(t) },
          { id: "action", header: tr("조치"), width: 100, minWidth: 92,
            cell: (t) => (actions.includes(t.id) ? <StatusIndicator type="success">{tr("조치함")}</StatusIndicator>
              : <StatusIndicator type="stopped">{tr("진단만")}</StatusIndicator>) },
        ]} />
      {(excluded || []).length > 0 && (
        <div>
          <Box variant="awsui-key-label">{tr("모니터링에 등록돼 있지만 조사하지 않는 것")}</Box>
          <ul className="md-list">{excluded.map((item) => <li key={`${item.engine}:${item.name}`}>{item.name} ({item.engine}) — {item.reason}</li>)}</ul>
        </div>
      )}
    </SpaceBetween>
  );
}

export function StackPlanTable({ stacks, removal = false }) {
  return (
    <Table variant="embedded" wrapLines items={stacks || []} trackBy="name" empty={tr("대상 스택이 없습니다.")}
      columnDefinitions={[
        // 목록이 긴 마지막 열에 최소 너비를 준다. 앞 열들의 고정 너비가 마법사의 좁은 본문을 다 차지하면 이 열이 70px로 줄어
        // 낱말마다 줄이 바뀌고 표가 수천 px 길이가 됐다 (1320px 화면에서 확인). 모자라면 표가 가로로 스크롤된다.
        { id: "order", header: tr("순서"), width: 60, minWidth: 56, cell: (s) => (stacks || []).indexOf(s) + 1 },
        { id: "name", header: tr("스택"), width: 220, minWidth: 190,
          cell: (s) => <><Box>{s.name}</Box><Box variant="small" color="text-body-secondary">{STACK_TITLE[s.key] || s.key}</Box></> },
        { id: "operation", header: tr("작업"), width: 130, minWidth: 110,
          cell: (s) => <><Box>{operationLabel(s.operation)}</Box>{s.status && <Box variant="small" color="text-body-secondary">{trx("지금 {0}", [s.status])}</Box>}</> },
        ...(removal ? [] : [{ id: "creates", header: tr("만드는 리소스"), minWidth: 280, cell: (s) => list(s.creates, tr("변경 없음")) }]),
      ]} />
  );
}

export default function PlanPreview({ plan }) {
  if (!plan) return null;
  const typed = (plan.master_secrets || []).filter((s) => s.typed);
  const metrics = plan.metrics || {};
  const approval = plan.approval || {};
  const network = plan.network || {};
  const labelMode = LABEL_MODES.find((m) => m.value === metrics.label_mode);
  const notes = planNotes(plan);
  const published = plan.base_exports?.published ? plan.base_exports.names || [] : [];
  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2" description={tr("아래 순서대로 한 작업이 차례로 배포합니다. 각 단계는 다시 실행해도 안전합니다.")}>{tr("만들어질 스택과 리소스")}</Header>}>
        <SpaceBetween size="m">
          <KeyValuePairs columns={4} items={[
            { label: tr("환경 이름"), value: plan.env_name || "-" },
            { label: tr("DB 접두사"), value: plan.infra_prefix || "-" },
            { label: tr("기반 Export"), value: INFRA_MODE_LABEL[plan.infra_mode] || plan.infra_mode || "-" },
            { label: tr("이번 실행"), value: operationLabel(plan.operation) },
          ]} />
          <StackPlanTable stacks={plan.stacks} />
          {published.length > 0 && (
            <div>
              <Box variant="awsui-key-label">{tr("이 콘솔이 게시하는 기반 Export")}</Box>
              {list(published)}
            </div>
          )}
          {notes.length > 0 && (
            <div>
              <Box variant="awsui-key-label">{tr("참고")}</Box>
              {list(notes)}
            </div>
          )}
        </SpaceBetween>
      </Container>

      {plan.target_source === TARGET_SOURCE.monitoring && (
        <Container header={<Header variant="h2" description={tr("이 콘솔이 모니터링하는 DB 입니다. 모니터링 대상이 바뀌면 다시 배포하지 않아도 조사 대상이 따라갑니다. 진단은 모니터링 계정(읽기 전용 세션)으로 합니다.")}>{tr("조사 대상")}</Header>}>
          <MonitoredTargetsTable targets={plan.targets} excluded={plan.targets_excluded}
            actions={(plan.databases || []).filter((d) => (d.accounts || []).length > 1).map((d) => d.identifier)} />
        </Container>
      )}

      <Container header={<Header variant="h2" description={tr("부트스트랩 Lambda가 마스터 계정으로 접속해 아래 계정을 만들고 권한을 줍니다. 콘솔은 DB에 접속하지 않습니다.")}>{tr("DB 계정과 권한")}</Header>}>
        <SpaceBetween size="m">
          {(plan.databases || []).some((d) => (d.accounts || []).length > 1) && <ActionScopeWarning />}
          <Table variant="embedded" wrapLines items={plan.databases || []} trackBy={(d) => `${d.engine}:${d.identifier}`}
            empty={plan.target_source === TARGET_SOURCE.monitoring ? tr("조치 계정을 만들 DB 를 고르지 않았습니다. 모니터링 계정으로 진단만 합니다.") : tr("대상 DB가 없습니다.")}
            columnDefinitions={[
              { id: "engine", header: tr("엔진"), width: 130, minWidth: 120, cell: (d) => ENGINE_TITLE[d.engine] || d.engine },
              // 같은 엔진에 더 고른 DB (추가 조치 대상): 계정 이름과 권한은 같고, 계정 시크릿을 부트스트랩 Lambda 가 따로 만든다
              // 칸 너비는 콘솔의 좁은 본문에 맞춘 값이다: 이 칸들을 넓히면 권한 칸이 줄어 긴 낱말이 표 밖으로 잘린다
              { id: "identifier", header: "DB", width: 150, minWidth: 130,
                cell: (d) => (d.extra ? <SpaceBetween size="xxxs"><span>{tr("{0} (포트 {1})", [d.identifier, d.port])}</span>
                  <Box variant="small" color="text-body-secondary">{tr("같은 엔진에 더 고른 DB")}</Box></SpaceBetween> : tr("{0} (포트 {1})", [d.identifier, d.port])) },
              // 계정마다 한 줄: 좁은 칸에서 이름이 글자 중간에서 끊겼다
              { id: "accounts", header: tr("만드는 계정"), width: 150, minWidth: 130,
                cell: (d) => ((d.accounts || []).length ? d.accounts.map((name) => <div key={name}>{name}</div>) : "-") },
              { id: "grants", header: tr("권한"), minWidth: 300, cell: (d) => list(d.grants) },
            ]} />
          <Table variant="embedded" wrapLines items={plan.master_secrets || []} trackBy={(s) => `${s.engine}:${s.identifier || ""}:${s.name}`}
            empty={tr("마스터 시크릿이 없습니다.")}
            header={<Header variant="h3" description={tr("값은 콘솔이 읽지 않습니다. 부트스트랩 Lambda 역할만 읽습니다.")}>{tr("마스터 시크릿")}</Header>}
            columnDefinitions={[
              { id: "engine", header: tr("엔진"), width: 180, minWidth: 150,
                cell: (s) => (s.identifier ? `${ENGINE_TITLE[s.engine] || s.engine} · ${s.identifier}` : ENGINE_TITLE[s.engine] || s.engine) },
              { id: "name", header: tr("시크릿 이름"), minWidth: 200, cell: (s) => s.name },
              { id: "typed", header: tr("고른 방법"), width: 190, minWidth: 170,
                cell: (s) => (s.typed ? <StatusIndicator type="warning">{tr("직접 입력")}</StatusIndicator> : <StatusIndicator type="success">{tr("후보 목록에서 선택")}</StatusIndicator>) },
            ]} />
          {typed.map((s) => <Alert key={`${s.engine}:${s.name}`} type="warning">{typedSecretNotice(s.name)}</Alert>)}
          {(plan.extra_targets || []).length > 0 && (
            <div>
              <Box variant="awsui-key-label">{tr("접두사에 걸려 조사 대상에 함께 들어가는 리소스")}</Box>
              {list(plan.extra_targets)}
            </div>
          )}
        </SpaceBetween>
      </Container>

      <Container header={<Header variant="h2">{tr("네트워크 · 지표 · 승인")}</Header>}>
        <ColumnLayout columns={3} variant="text-grid">
          <SpaceBetween size="s">
            <div><Box variant="awsui-key-label">VPC</Box><Box>{network.vpc_id || "-"} ({network.vpc_cidr || tr("CIDR 확인 불가")})</Box></div>
            <div><Box variant="awsui-key-label">{tr("Lambda 서브넷")}</Box>{list(network.subnet_ids)}</div>
          </SpaceBetween>
          <SpaceBetween size="s">
            <div>
              <Box variant="awsui-key-label">{tr("지표 원본 (AMP)")}</Box>
              <Box>{metrics.amp_workspace ? `${metrics.amp_workspace.alias || metrics.amp_workspace.id} (${metrics.amp_workspace.id})`
                : tr("사용 안 함 — PromQL 상태 점검과 AMP 도구가 데이터를 돌려주지 않습니다")}</Box>
            </div>
            <div><Box variant="awsui-key-label">{tr("라벨 방식")}</Box><Box>{labelMode?.label || metrics.label_mode || "-"}</Box></div>
            <div><Box variant="awsui-key-label">{tr("Valkey job 이름")}</Box><Box>{metrics.redis_job || "-"}</Box></div>
          </SpaceBetween>
          <SpaceBetween size="s">
            <div><Box variant="awsui-key-label">{tr("승인자 그룹 (Cognito)")}</Box><Box>{approval.cognito_group || tr("없음")}</Box></div>
            <div>
              <Box variant="awsui-key-label">{tr("IAM 승인 역할")}</Box>
              <Box>{(approval.iam_roles || []).length ? approval.iam_roles.join(", ")
                : approval.iam_path_closed ? tr("없음 — IAM 자격 증명으로 승인하는 경로는 닫힙니다") : tr("없음")}</Box>
            </div>
            <div><Box variant="awsui-key-label">{tr("알람 자동 시작")}</Box><Box>{plan.alarm_trigger === "ENABLED" ? tr("켜짐") : tr("꺼짐")}</Box></div>
            <div><Box variant="awsui-key-label">{tr("알림 이메일")}</Box><Box>{plan.notify_email || tr("설정 안 함")}</Box></div>
          </SpaceBetween>
        </ColumnLayout>
      </Container>

      <Container header={<Header variant="h2">{tr("에이전트")}</Header>}>
        <KeyValuePairs columns={3} items={[
          { label: tr("Harness 이름"), value: plan.harness_name || "-" },
          { label: tr("모델 · 기본 등급"), value: plan.model || tr("고정 템플릿의 기본값") },
          { label: tr("서비스 조사 (Application Signals)"), value: serviceInvestigationSummary(plan) },
        ]} />
      </Container>

      <Container header={<Header variant="h2" description={tr("배포에 전달할 설정을 확인할 수 있습니다. 계정 ID는 가려져 있고 마스터 시크릿은 이름으로 적혀 있습니다.")}>{tr("배포 스크립트 설정값")}</Header>}>
        <details><summary>{tr("자세히 보기")}</summary>
          <pre className="yaml">{parametersText(plan.parameters) || tr("변수가 없습니다")}</pre>
        </details>
      </Container>

      <Container header={<Header variant="h2" description={tr("AI 스택을 나중에 제거해도 아래 리소스는 지워지지 않습니다. 직접 정리해야 합니다.")}>{tr("제거해도 남는 것")}</Header>}>
        {list(planLines(plan.retained_on_removal), tr("남는 리소스가 없습니다."))}
      </Container>
    </SpaceBetween>
  );
}
