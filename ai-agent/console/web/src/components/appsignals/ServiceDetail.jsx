// 서비스 상세: 실시간 상태 점검(HC-APP-*), 오퍼레이션, 의존성(표·지도), 호출하는 서비스, SLO, "이 서비스 조사 시작".
// 조사 시작은 AI 스택이 연결돼 있고 서비스가 조사 대상 목록에 있을 때만 켜진다. 조회 부분은 AI 스택 없이도 동작한다.
import { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";
import { fmtTime } from "../../format.js";
import { healthInvestigationSymptom, healthRuleText } from "../../health-model.js";
import {
  DEFAULT_SERVICE_SYMPTOM, countText, errorView, healthNote, healthRows, healthStatus, healthValue, investigateBlocker, msText, remoteTypeLabel,
  sectionCounter, sectionEmptyText, serviceHref, tracesHref, windowText,
} from "../../appsignals-model.js";
import Sparkline from "../Sparkline.jsx";
import DependencyMap from "./DependencyMap.jsx";
import { MiniTrend, RequestError, SectionErrors } from "./ServiceTable.jsx";
import { SloRows } from "./SloTable.jsx";
import { t } from "../../i18n.js";
import { tx } from "../../i18n-jsx.js";

// 실시간 상태 점검 표. 값이 없으면 "수집 없음", 판정은 "확인 불가".
export function HealthChecks({ health, error, onRetry, busy = false, title = t("실시간 상태 점검") }) {
  if (!health) {
    if (error) return <RequestError error={error} onRetry={onRetry} busy={busy} header={t("상태 점검을 불러오지 못했습니다")} />;
    return <Box color="text-body-secondary"><Spinner /> {t("상태 점검을 불러오는 중")}</Box>;
  }
  const rows = healthRows(health);
  const counts = health.counts || {};
  return (
    <SpaceBetween size="s">
      {error && <RequestError error={error} onRetry={onRetry} busy={busy} stale header={t("상태 점검을 갱신하지 못했습니다")} />}
      <Table
        trackBy="id" items={rows} variant="embedded" wrapLines
        header={<Header variant="h3" counter={`(${rows.length})`}
          description={t("마지막 조회 {0} · 구간 최악값 기준 시작 {1} · 5xx 비율이 5%보다 낮으면 이 점검은 정상으로 표시합니다 · 확인 불가는 값이 없다는 뜻이며 0 이나 정상으로 보지 않습니다", [fmtTime(health.observed_at), fmtTime(health.since)])}
          actions={<SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <StatusIndicator type={counts.ABNORMAL ? "error" : "success"}>{tx("이상 {0}", [countText(counts.ABNORMAL)])}</StatusIndicator>
            <Box color="text-body-secondary">{tx("정상 {0} · 확인 불가 {1}", [countText(counts.OK), countText(counts.UNKNOWN)])}</Box>
            {onRetry && <Button iconName="refresh" ariaLabel={t("상태 점검 새로고침")} loading={busy} onClick={onRetry} />}
          </SpaceBetween>}>
          {title}
        </Header>}
        columnDefinitions={[
          { id: "status", header: t("상태"), width: 130, cell: (r) => {
            const st = healthStatus(r.status);
            return <StatusIndicator type={st.type}>{st.label}</StatusIndicator>;
          } },
          { id: "title", header: t("항목"), minWidth: 200, cell: (r) => (
            <SpaceBetween size="xxxs">
              <span>{r.title}</span>
              <Box variant="code" fontSize="body-s" color="text-body-secondary">{r.id}</Box>
              {/* 확인 불가의 이유 (데이터 없음 · 오래된 값 · 조회 실패). 조회 실패를 "값이 없다"로만 보이지 않게 한다 */}
              {!!healthNote(r) && <Box fontSize="body-s" color="text-status-warning">{healthNote(r)}</Box>}
            </SpaceBetween>
          ) },
          { id: "value", header: t("현재값"), width: 120,
            cell: (r) => <Box fontWeight={r.status === "ABNORMAL" ? "bold" : "normal"}>{healthValue(r.value, r.unit)}</Box> },
          { id: "peak", header: t("구간 최악값"), width: 120, cell: (r) => healthValue(r.peak, r.unit) },
          { id: "rule", header: t("ABNORMAL 기준"), minWidth: 130, cell: (r) => healthRuleText(r) },
          { id: "base", header: t("직전 1시간 평균"), width: 130, cell: (r) => healthValue(r.baseline_1h, r.unit) },
          { id: "spark", header: t("추이"), width: 190,
            cell: (r) => <Sparkline points={r.points} threshold={r.threshold} abnormal={r.status === "ABNORMAL"} /> },
        ]}
        empty={<Box textAlign="center">{t("점검 항목이 없습니다")}</Box>}
      />
    </SpaceBetween>
  );
}

function Operations({ operations }) {
  return <Table trackBy="operation" items={operations || []} variant="embedded" wrapLines
    columnDefinitions={[
      { id: "operation", header: t("오퍼레이션"), minWidth: 220, cell: (o) => <Box variant="code">{o.operation}</Box> },
      { id: "requests", header: t("요청 수"), cell: (o) => countText(o.requests) },
      { id: "p99", header: t("p99 지연"), cell: (o) => msText(o.latency_p99_ms) },
      { id: "fault", header: "5xx", cell: (o) => (
        <Box color={Number(o.fault) > 0 ? "text-status-error" : "inherit"} fontWeight={Number(o.fault) > 0 ? "bold" : "normal"}>{countText(o.fault)}</Box>
      ) },
      { id: "error", header: "4xx", cell: (o) => countText(o.error) },
      { id: "trend", header: t("p99 추이"), width: 180,
        cell: (o) => <MiniTrend points={o.series?.latency_p99_ms} label={t("{0} p99 지연 추이", [o.operation])} bad={Number(o.fault) > 0} /> },
    ]}
    empty={<Box textAlign="center">{sectionEmptyText(operations, t("보고된 오퍼레이션이 없습니다"), t("오퍼레이션 목록을"))}</Box>} />;
}

function Dependencies({ rows, dependents = false }) {
  return <Table trackBy={(d) => `${d.operation}|${d.remote_type}|${d.remote_name}|${d.remote_operation}`} items={rows || []} variant="embedded" wrapLines
    columnDefinitions={[
      { id: "operation", header: dependents ? t("호출하는 쪽 오퍼레이션") : t("이 서비스의 오퍼레이션"), minWidth: 180, cell: (d) => d.operation || "-" },
      { id: "remote", header: dependents ? t("호출하는 서비스") : t("호출 대상"), minWidth: 220, cell: (d) => (
        <span>
          <Badge color={d.remote_type === "service" ? "blue" : "grey"}>{remoteTypeLabel(d.remote_type)}</Badge>{" "}
          {d.remote_type === "service" ? <Link href={serviceHref(d.remote_name)}>{d.remote_name}</Link> : <Box variant="code">{d.remote_name}</Box>}
        </span>
      ) },
      { id: "remote_operation", header: t("대상 오퍼레이션"), minWidth: 140, cell: (d) => d.remote_operation || "-" },
      { id: "calls", header: t("호출 수"), cell: (d) => countText(d.calls) },
      { id: "p99", header: t("p99 지연"), cell: (d) => msText(d.latency_p99_ms) },
      { id: "fault", header: "5xx", cell: (d) => (
        <Box color={Number(d.fault) > 0 ? "text-status-error" : "inherit"} fontWeight={Number(d.fault) > 0 ? "bold" : "normal"}>{countText(d.fault)}</Box>
      ) },
    ]}
    empty={<Box textAlign="center">{dependents
      ? sectionEmptyText(rows, t("이 서비스를 호출한 서비스가 관측되지 않았습니다"), t("호출하는 서비스 목록을"))
      : sectionEmptyText(rows, t("관측된 의존성 호출이 없습니다"), t("의존성 목록을"))}</Box>} />;
}

export default function ServiceDetail({
  name, detail, error, loading = false, onRetry, health, healthError, healthLoading = false, onHealthRetry,
  ready = false, agentError = "", deploymentPending = false, busy = false, onInvestigate, openStartForm = false,
}) {
  const [asking, setAsking] = useState(false);
  const [symptom, setSymptom] = useState("");
  const [openedFor, setOpenedFor] = useState(null);
  useEffect(() => {
    if (!openStartForm) {
      setOpenedFor(null);
    } else if (detail && ready && detail.service?.investigable && openedFor !== name) {
      setSymptom(health ? healthInvestigationSymptom(healthRows(health), health.observed_at) : DEFAULT_SERVICE_SYMPTOM);
      setAsking(true);
      setOpenedFor(name);
    }
  }, [openStartForm, !!detail, ready, !!detail?.service?.investigable, name]);

  if (!detail) {
    const view = errorView(error);
    if (view?.code === "not_found") {
      return <Alert type="warning" header={t("이 서비스를 찾을 수 없습니다")} action={<Button href="#/appsignals">{t("서비스 목록")}</Button>}>
        {tx("{0} 은(는) 이 콘솔의 클러스터에서 보고된 서비스가 아닙니다. 최근 3시간 안에 요청을 받은 서비스만 열 수 있습니다.", [name])}
      </Alert>;
    }
    if (error) return <RequestError error={error} onRetry={onRetry} busy={loading} header={t("서비스 상세를 불러오지 못했습니다")} />;
    return <Box textAlign="center" padding="xxl"><Spinner size="large" /> {t("서비스 상세를 불러오는 중")}</Box>;
  }

  const svc = detail.service || { service: name };
  const blocker = investigateBlocker({ ready, investigable: !!svc.investigable, busy, agentError, deploymentPending });
  const openStart = () => {
    setSymptom(health ? healthInvestigationSymptom(healthRows(health), health.observed_at) : DEFAULT_SERVICE_SYMPTOM);
    setAsking(true);
  };
  const submit = async () => {
    if (blocker || !symptom.trim()) return;
    if (await onInvestigate?.(svc.service, symptom)) setAsking(false);
  };

  return (
    <SpaceBetween size="l">
      <Link href="#/appsignals">{t("← 서비스 목록으로")}</Link>
      {error && <RequestError error={error} onRetry={onRetry} busy={loading} stale header={t("서비스 상세를 갱신하지 못했습니다")} />}
      <SectionErrors errors={detail.errors} onRetry={onRetry} busy={loading} />
      <Container header={
        <Header variant="h2" description={[svc.environment, windowText(detail.window)].filter(Boolean).join(" · ")}
          actions={<SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Button href={tracesHref({ service: svc.service })}>{t("트레이스 보기")}</Button>
            {onRetry && <Button iconName="refresh" ariaLabel={t("서비스 상세 새로고침")} loading={loading} onClick={onRetry} />}
            <Button variant="primary" iconName="search" disabled={!!blocker} onClick={openStart}>{t("이 서비스 조사 시작")}</Button>
          </SpaceBetween>}>
          {svc.service}
        </Header>}>
        <SpaceBetween size="s">
          <ColumnLayout columns={3} variant="text-grid">
            <div><Box variant="awsui-key-label">{t("환경")}</Box><Box variant="code">{svc.environment || "-"}</Box></div>
            <div><Box variant="awsui-key-label">{t("조사 대상 ID")}</Box>{svc.target_id ? <Box variant="code">{svc.target_id}</Box> : <Box color="text-body-secondary">{t("조사 대상 아님")}</Box>}</div>
            <div><Box variant="awsui-key-label">{t("AI 조사")}</Box>
              {blocker ? <><StatusIndicator type={ready ? "info" : deploymentPending ? "pending" : agentError ? "error" : "stopped"}>{blocker}</StatusIndicator>
                {!ready && agentError && <details><summary>{t("자세히 보기")}</summary><Box variant="code">{agentError}</Box></details>}</>
                : <StatusIndicator type="success">{t("조사 시작 가능")}</StatusIndicator>}</div>
          </ColumnLayout>
          <HealthChecks health={health} error={healthError} onRetry={onHealthRetry} busy={healthLoading} />
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2" counter={sectionCounter(detail.operations)}
        description={t("헬스 체크·장애 주입용 경로(/health, /chaos…)는 맨 아래에 둡니다")}>{t("오퍼레이션")}</Header>}>
        <Operations operations={detail.operations} />
      </Container>
      <Container header={<Header variant="h2" counter={sectionCounter(detail.dependencies)}
        description={t("이 서비스가 호출한 서비스·데이터베이스·캐시 (관측된 호출만)")}>{t("의존성")}</Header>}>
        <SpaceBetween size="m">
          <DependencyMap map={detail.map} label={t("{0} 의존성 지도", [svc.service])} />
          <Dependencies rows={detail.dependencies} />
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2" counter={sectionCounter(detail.dependents)}>{t("이 서비스를 호출하는 서비스")}</Header>}>
        <Dependencies rows={detail.dependents} dependents />
      </Container>
      <Container header={<Header variant="h2" counter={sectionCounter(detail.slos)}>SLO</Header>}>
        <SloRows slos={detail.slos} embedded />
      </Container>
      {asking && (
        <Modal visible onDismiss={() => !busy && setAsking(false)} header={t("이 서비스 조사 시작")}
          footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" disabled={busy} onClick={() => setAsking(false)}>{t("취소")}</Button>
            <Button variant="primary" loading={busy} disabled={!symptom.trim() || !!blocker} onClick={submit}>{t("조사 시작")}</Button>
          </SpaceBetween></Box>}>
          <FormField label={t("증상")} description={t("대상 {0} · 조사는 권고까지만 제시합니다 (실행 단계 없음) · Bedrock 비용 발생", [svc.target_id || svc.service])}>
            <Textarea value={symptom} onChange={({ detail: d }) => setSymptom(d.value)} rows={3} />
          </FormField>
        </Modal>
      )}
    </SpaceBetween>
  );
}
