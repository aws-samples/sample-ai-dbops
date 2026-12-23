// AI 스택 배포의 상태 화면: 여섯 스택과 소유 판정, 진행 중이거나 마지막 작업, AI 백엔드 연결, 할 수 있는 일.
// 무엇을 보여 주고 어떤 버튼을 켤지는 ai-deploy-model.js 의 viewState · actionsFor 가 서버 응답에서 정한다.
// 받은 값만 그린다. 조회와 요청은 pages/AiDeploy.jsx 가 맡는다.
import { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import StateBadge from "@installer-ui/components/StateBadge.jsx";
import { fmtTime } from "../../format.js";
import {
  AI_DEPLOY_HREF, INSTALLER_GROUP, STACK_TITLE, TEXT, actionsFor, activityPolicyBundleText, connectionItems, deploymentItems, jobHref, jobTitle, ownershipLabel,
  retainedLines, stackBadge, viewState,
} from "../../ai-deploy-model.js";
import { JobResult } from "./JobPanel.jsx";
import TypedConfirmModal from "./TypedConfirmModal.jsx";
import { t } from "../../i18n.js";
import { tx } from "../../i18n-jsx.js";

const PREREQUISITES = [
  t("조사 대상은 이 콘솔이 모니터링하는 DB 입니다 (설치 · 배포에서 등록한 Aurora, RDS for MySQL · PostgreSQL · SQL Server, 캐시). 모니터링 대상이 바뀌면 다시 배포하지 않아도 따라갑니다. 진단은 모니터링 계정으로 합니다."),
  t("승인된 조치까지 실행하려면, 조치할 DB 의 마스터 계정 시크릿이 Secrets Manager 에 있어야 합니다 (기본 또는 AWS 관리형 KMS 키, PostgreSQL 은 17 이상). 콘솔은 그 값을 읽지 않습니다."),
  t("모니터링 설치가 없는 콘솔에서는 엔진마다 DB 하나를 고르고, 이름이 같은 접두사(3자 이상)로 시작하는 DB 를 조사합니다."),
  t("Lambda가 들어갈 프라이빗 서브넷에 NAT 경로가 있고, DB 보안 그룹이 그 서브넷을 허용해야 DB 를 직접 조회할 수 있습니다. 콘솔은 보안 그룹을 바꾸지 않습니다."),
  t("지표는 Amazon Managed Service for Prometheus(AMP) 워크스페이스에서만 읽습니다. 없어도 배포는 되지만 지표 화면은 비어 있습니다."),
  t("배포·제거에는 설치 권한({0} 그룹)이 필요합니다.", [INSTALLER_GROUP]),
];

function Intro() {
  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2">{t("배포하면 만들어지는 것")}</Header>}>
        <SpaceBetween size="s">
          <Box>{t("배포 마법사에서 조사 대상과 조치할 DB를 확인하면, 작업 하나가 스택 여섯 개를 차례로 만듭니다: 배포 전용 역할(ai-deployer), 기반 스택(bootstrap), 진단 도구 · Gateway, 에이전트 Harness, 조치 실행기, 인시던트 워크플로. 마법사에서 서비스 조사를 켜면 서비스 조사 도구 스택이 하나 더해져 일곱 개입니다.")}</Box>
          <Box>{t("PostgreSQL·MySQL DB를 조치 대상으로 고른 경우에만 해당 DB에 읽기 전용 계정과 조치 계정을 만듭니다. SQL Server는 조사만 하며 조치 계정을 만들지 않습니다. IAM 역할과 AgentCore 리소스는 배포 계획에 따라 만들고, 환경 이름을 입력해야 배포가 시작됩니다.")}</Box>
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2" description={t("마법사의 검토 단계가 아래 조건을 실제 환경에서 점검하고, 모자란 것을 정확히 알려 줍니다.")}>{t("사전 요건")}</Header>}>
        <ul className="md-list">{PREREQUISITES.map((line) => <li key={line}>{line}</li>)}</ul>
      </Container>
    </SpaceBetween>
  );
}

function StackTable({ stacks }) {
  return (
    <Table variant="container" wrapLines items={stacks || []} trackBy="key" empty={t("스택 정보가 없습니다.")}
      header={<Header variant="h2" description={t("상태는 CloudFormation에서 읽은 값입니다. 이 콘솔이 배포한 스택만 바꾸거나 지웁니다.")}>{t("스택")}</Header>}
      columnDefinitions={[
        // 마지막 열(시각)에 최소 너비를 준다. 앞 열의 고정 너비가 본문을 다 차지하면 시각이 네 줄로 꺾였다
        { id: "name", header: t("스택"), width: 270, minWidth: 210,
          cell: (s) => <><Box>{s.name}</Box><Box variant="small" color="text-body-secondary">{STACK_TITLE[s.key] || s.key}</Box></> },
        { id: "status", header: t("CloudFormation 상태"), width: 220, minWidth: 180,
          cell: (s) => { const b = stackBadge(s); return <StatusIndicator type={b.type}>{b.label}</StatusIndicator>; } },
        { id: "ownership", header: t("소유"), width: 170, minWidth: 140, cell: (s) => ownershipLabel(s) },
        { id: "updated", header: t("마지막 변경"), minWidth: 190, cell: (s) => (s.updated ? fmtTime(s.updated) : "-") },
      ]} />
  );
}

function Connection({ connection }) {
  return (
    <Container header={<Header variant="h2" description={t("AI 장애 대응 화면이 쓰는 백엔드의 현재 연결 상태입니다.")}>{t("콘솔 연결")}</Header>}>
      <KeyValuePairs columns={4} items={connectionItems(connection).map((item) => ({
        label: item.label,
        value: item.time ? (item.value ? fmtTime(item.value) : "-")
          : <StatusIndicator type={item.ok ? "success" : "stopped"}>{item.value}</StatusIndicator>,
      }))} />
    </Container>
  );
}

function LastJob({ job, record, linked }) {
  return (
    <Container header={<Header variant="h2"
      actions={linked ? <SpaceBetween direction="horizontal" size="s">
        <Link href={jobHref(job.id)}>{t("로그 보기")}</Link><Link href={AI_DEPLOY_HREF.jobs}>{t("작업 기록")}</Link>
      </SpaceBetween> : undefined}>{t("마지막 작업")}</Header>}>
      <SpaceBetween size="m">
        <KeyValuePairs columns={4} items={[
          { label: t("작업"), value: jobTitle(job) },
          { label: t("상태"), value: <StateBadge state={job.status} /> },
          { label: t("마지막 단계"), value: job.step || "-" },
          { label: t("시작 · 종료"), value: `${job.started ? fmtTime(job.started) : "-"} · ${job.ended ? fmtTime(job.ended) : "-"}` },
        ]} />
        {record?.id === job.id && record.result && <JobResult result={record.result} />}
      </SpaceBetween>
    </Container>
  );
}

function CurrentJob({ job }) {
  return (
    <Container header={<Header variant="h2">{t("진행 중인 작업")}</Header>}>
      <KeyValuePairs columns={3} items={[
        { label: t("작업"), value: jobTitle(job) },
        { label: t("현재 단계"), value: job?.step || "-" },
        { label: t("시작"), value: job?.started ? fmtTime(job.started) : "-" },
      ]} />
    </Container>
  );
}

export default function StatusPanel({ status, error, busyAction = "", lastJob = null, jobView = null, onAction = () => {}, onRecover = () => {} }) {
  const [recoverOpen, setRecoverOpen] = useState(false);
  const view = viewState(status, error);
  const buttons = actionsFor(view.kind === "unavailable" ? null : status);
  const job = status?.job || {};
  const running = ["deploying", "removing"].includes(view.kind);
  const click = (id) => (id === "recover" ? setRecoverOpen(true) : onAction(id));

  return (
    <ContentLayout header={<Header variant="h1" description={TEXT.description}
      actions={buttons.length > 0 && <SpaceBetween direction="horizontal" size="xs">
        {buttons.map((b) => (
          <Button key={b.id} variant={b.variant} iconName={b.id === "refresh" ? "refresh" : undefined} loading={busyAction === b.id}
            disabled={b.disabled || (Boolean(busyAction) && busyAction !== b.id)} disabledReason={b.disabled && b.reason ? b.reason : undefined}
            onClick={() => click(b.id)}>{b.label}</Button>
        ))}
      </SpaceBetween>}>{TEXT.title}</Header>}>
      <SpaceBetween size="l">
        {view.kind === "loading" && <Box padding="l"><Spinner /> {t("배포 상태를 확인하고 있습니다.")}</Box>}
        {view.alert && <Alert type={view.alert.type}
          action={view.kind === "error" ? <Button onClick={() => onAction("refresh")}>{t("다시 시도")}</Button> : undefined}>{view.alert.text}</Alert>}
        {view.notices.map((notice) => <Alert key={notice.id} type={notice.type}>{notice.text}</Alert>)}
        {view.show.intro && <Intro />}
        {view.show.retained && (
          <Container header={<Header variant="h2" description={t("이전 제거나 롤백에서 지워지지 않은 리소스입니다. 필요 없으면 직접 정리하세요. 같은 DB 계정 이름은 다시 쓸 수 없습니다.")}>{t("남아 있는 리소스")}</Header>}>
            <ul className="md-list">{retainedLines(status.retained).map((line) => <li key={line}>{line}</li>)}</ul>
          </Container>
        )}
        {running && (jobView || <CurrentJob job={job.current} />)}
        {!running && job.last && view.kind !== "loading" && view.kind !== "unavailable" &&
          <LastJob job={job.last} record={view.show.lastJob ? lastJob : null} linked={view.canDeploy} />}
        {view.show.stacks && <StackTable stacks={status.stacks} />}
        {status?.activity_policy_bundle && view.kind !== "unavailable" && view.kind !== "error" &&
          <Alert type={status.activity_policy_bundle.status === "deployed" && !error ? "success" : "warning"}>
            {tx("활동 정책: {0}", [error ? t("적용 확인 불가 · 마지막 상태 새로고침 실패") : activityPolicyBundleText(status.activity_policy_bundle)])}
          </Alert>}
        {view.show.connection && <Connection connection={status.connection} />}
        {view.show.deployment && (
          <Container header={<Header variant="h2" description={t("AI 스택 엔진은 에이전트가 사용할 수 있는 엔진 목록이며 조사 대상이나 조치 계정을 만든 DB 목록은 아닙니다. SQL Server는 조사만 하고, PostgreSQL과 MySQL은 DB를 고른 경우에만 조치 계정을 만들 수 있습니다. 계정을 실제로 만들었는지는 이 줄로 알 수 없습니다.")}>{t("배포 정보")}</Header>}>
            <KeyValuePairs columns={4} items={deploymentItems(status).map((item) => ({
              label: item.label, value: item.time ? (item.value ? fmtTime(item.value) : "-") : item.value,
            }))} />
          </Container>
        )}
      </SpaceBetween>
      <TypedConfirmModal visible={recoverOpen} title={t("이 콘솔로 가져오기")} expected={status?.env_name || ""} subject={t("환경 이름")}
        actionLabel={t("가져오기")} loading={busyAction === "recover"}
        danger={t("가져오면 이 콘솔이 이 AI 스택에 다시 연결하고 제거할 수 있게 됩니다. 같은 환경 이름을 쓰는 다른 콘솔이 있다면, 이 콘솔이 다음 작업을 실행한 뒤에는 그 콘솔이 이 스택을 다룰 수 없습니다.")}
        onCancel={() => setRecoverOpen(false)} onConfirm={(text) => { setRecoverOpen(false); onRecover(text); }}>
        <Box>{t("이 콘솔에 같은 배포의 입력 값 기록이 없으면, 가져온 배포는 연결 새로 고침과 제거만 할 수 있고 다시 실행할 수는 없습니다.")}</Box>
      </TypedConfirmModal>
    </ContentLayout>
  );
}
