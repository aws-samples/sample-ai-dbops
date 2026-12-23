import { useCallback, useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Header from "@cloudscape-design/components/header";
import Pagination from "@cloudscape-design/components/pagination";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import TextFilter from "@cloudscape-design/components/text-filter";
import { api, setSession } from "./api.js";
import { fmtRecordedTime, healthValue } from "./format.js";
import Settings from "./pages/Settings.jsx";
import ActivityPolicies from "./pages/ActivityPolicies.jsx";
import ActionReports from "./pages/ActionReports.jsx";
import ChangeReview, { liveLabel, statusLabel } from "./pages/ChangeReview.jsx";
import CentralApproval from "./pages/CentralApproval.jsx";
import CentralDiagnosis from "./pages/CentralDiagnosis.jsx";
import "./unified.css";
import { t } from "./i18n.js";
import { tx } from "./i18n-jsx.js";

const SETTINGS = [
  ["monitoring", t("DB 엔진별 모니터링")], ["scope", t("계정 · 리전")],
  ["schedules", t("수집 주기")], ["daily-reporting", t("일일 설정 · 스키마 수집")],
  ["sns", t("SNS 알림")], ["assignments", t("수집 스크립트")],
  ["policies", t("액션별 정책")], ["targets", t("감시 대상 등록")],
  ["ai-thresholds", t("AI 분석 임계치")],
];
export const CENTRAL_NAV_ITEMS = [
  { type: "link", text: t("관리 상태"), href: "#/central/health" },
  ...SETTINGS.map(([page, text]) => ({ type: "link", text, href: `#/central/settings/${page}` })),
  { type: "link", text: t("진단 · 조치 카탈로그"), href: "#/central/catalog" },
  { type: "link", text: t("실행 · 사후 리포트"), href: "#/central/reports" },
  { type: "link", text: t("구성 변경 · 감사 기록"), href: "#/central/history" },
];
const TITLES = Object.fromEntries(CENTRAL_NAV_ITEMS.map(item => [item.href, item.text]));
function Json({ value }) { return <pre className="settings-diff">{JSON.stringify(value, null, 2)}</pre>; }
function ReadError({ error, retry }) { return <Alert type="error" action={<Button onClick={retry}>{t("다시 조회")}</Button>}>{error}</Alert>; }
export function ConnectionNotice({source,connection}) {
  if(source?.bound===false&&connection?.source==="none")return <Alert type="info" header={t("기본 배포를 기다리는 중")}>{t("기본 배포(2장)가 끝나면 연결됩니다. 지금은 운영 조회 결과를 확인할 수 없습니다.")}{connection?.note&&<ExpandableSection headerText={t("자세히 보기")}>{connection.note}</ExpandableSection>}</Alert>;
  if(source?.bound===true&&connection?.source==="none")return <Alert type="warning" header={t("운영 조회가 연결되지 않았습니다")}>{t("기본 배포가 진행 중이라면 2장이 끝난 뒤 다시 조회하세요. 배포가 완료됐는데도 계속 연결되지 않으면 연결 상태를 확인하세요. 운영 수집 상태는 미확인입니다.")}{connection.note&&<ExpandableSection headerText={t("자세히 보기")}>{connection.note}</ExpandableSection>}</Alert>;
  return null;
}

// This component deliberately has no top navigation, login screen, theme
// provider or global CSS. The AI application owns the shared shell.
export default function UnifiedCentral({ route = "#/central/health", session }) {
  const [access, setAccess] = useState(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    setAccess(null); setError(""); setSession(null);
    Promise.all([api("/api/session"), api("/api/config")]).then(([identity, config]) => {
      if (!active) return;
      if (!identity?.user?.role || !identity.csrf_token) throw new Error(t("중앙 콘솔의 로그인 정보를 확인할 수 없습니다."));
      setSession(identity); setAccess({ session: identity, config });
    }).catch(e => { if (active) setError(e.message); });
    return () => { active = false; setSession(null); };
  }, [session?.user, attempt]);
  if (error) return <ReadError error={error} retry={() => setAttempt(n => n + 1)} />;
  if (!access) return <Box padding="l"><Spinner /> {t("중앙 관리 작업공간을 확인하는 중입니다.")}</Box>;
  const section = route.match(/^#\/central\/settings\/([a-z-]+)$/)?.[1];
  const source = access.config.managed_source;
  let page;
  if (SETTINGS.some(([key]) => key === section)) {
    page = <Settings key={section} section={section} session={access.session} config={access.config} />;
  } else if (route === "#/central/catalog") {
    page = <Catalog />;
  } else if (route === "#/central/reports") {
    page = <Reports session={access.session} />;
  } else if (route === "#/central/history") {
    page = <History session={access.session} config={access.config} />;
  } else if (route === "#/central/health" || route === "#/central") {
    page = <Health source={source} connection={access.config.connection} />;
  } else {
    page = <Alert type="error">{t("중앙 관리 메뉴를 선택하세요.")}</Alert>;
  }
  return <div className="unified-central"><SpaceBetween size="l">
    <Alert type="info" header={source?.bound === true ? t("관리 대상: {0} · 네임스페이스 {1}", [source.cluster, source.namespace])
      : source?.bound === false ? t("관리 대상: 아직 없음 (기본 배포 전)")
      : t("관리 작업공간: {0} · {1}", [source?.name || access.config.account, source?.variant || access.config.variant])}>
      {tx("{0} 현재 중앙 권한: {1}.", [source?.note || t("명시적으로 연결한 작업공간의 구성 파일을 관리합니다."), access.session.user.role])}
    </Alert>
    <ConnectionNotice source={source} connection={access.config.connection}/>
    {page}
  </SpaceBetween></div>;
}

function useRead(path) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  const reload = useCallback(() => setVersion(n => n + 1), []);
  useEffect(() => {
    const controller = new AbortController();
    setData(null); setError("");
    api(path, { signal: controller.signal }).then(setData).catch(e => {
      if (e.name !== "AbortError") setError(e.message);
    });
    return () => controller.abort();
  }, [path, version]);
  return { data, error, reload };
}

function Catalog() {
  const { data, error, reload } = useRead("/api/activity-policies");
  return <ContentLayout header={<Header variant="h1" actions={<Button onClick={reload} iconName="refresh">{t("새로고침")}</Button>}>{TITLES["#/central/catalog"]}</Header>}>
    {error ? <ReadError error={error} retry={reload} /> : !data ? <Spinner /> :
      <ActivityPolicies data={data.data} disabled saving={false} completed={0} onDraft={() => {}} beforeSwitch={() => true} />}
  </ContentLayout>;
}

function Reports({ session }) {
  const executions = useRead("/api/execution-approvals");
  const diagnoses = useRead("/api/diagnoses");
  const [selected, setSelected] = useState(null);
  return <ContentLayout header={<Header variant="h1">{TITLES["#/central/reports"]}</Header>}><SpaceBetween size="l">
    <ActionReports />
    <Container header={<Header variant="h2" actions={<Button onClick={executions.reload} iconName="refresh">{t("새로고침")}</Button>}>{t("중앙 실행 승인 기록")}</Header>}>
      {executions.error ? <ReadError error={executions.error} retry={executions.reload} /> : !executions.data ? <Spinner /> : <SpaceBetween size="m">
        <Alert type={executions.data.status === "unavailable" ? "warning" : "info"}>{executions.data.reason || t("기록된 승인 상태입니다. 실제 조치 완료 여부는 사후 리포트에서 확인하세요.")}</Alert>
        <Table items={executions.data.items || []} trackBy="id" columnDefinitions={[
          { id: "id", header: t("요청"), cell: r => <Button variant="link" onClick={() => setSelected(r)}>{r.id || r.request_id}</Button> },
          { id: "target", header: t("대상"), cell: r => r.target || r.target_id || t("미확인") },
          { id: "action", header: t("조치"), cell: r => r.action || t("미확인") },
          { id: "status", header: t("상태"), cell: r => r.status || t("미확인") },
          { id: "summary", header: t("근거"), cell: r => r.summary || "" },
        ]} empty={<Box>{t("조회된 승인 기록이 없습니다.")}</Box>} />
      </SpaceBetween>}
    </Container>
    {selected && <CentralApproval key={`${selected.id || selected.request_id}:${selected.status}`} item={selected} session={session} onUpdated={executions.reload} />}
    <CentralDiagnosis data={diagnoses.data || { configured: false, targets: [] }} session={session} onUpdated={diagnoses.reload} loading={!diagnoses.data && !diagnoses.error} unavailable={!!diagnoses.error} />
    <Container header={<Header variant="h2" actions={<Button onClick={diagnoses.reload} iconName="refresh">{t("새로고침")}</Button>}>{t("중앙 진단 기록")}</Header>}>
      {diagnoses.error ? <ReadError error={diagnoses.error} retry={diagnoses.reload} /> : !diagnoses.data ? <Spinner /> : <SpaceBetween size="m">
        <Box>{diagnoses.data.note}</Box>
        <ExpandableSection headerText={t("저장된 중앙 진단 ({0})", [diagnoses.data.history?.length || 0])}><Json value={diagnoses.data.history || []} /></ExpandableSection>
      </SpaceBetween>}
    </Container>
  </SpaceBetween></ContentLayout>;
}

function History({ session, config }) {
  const changes = useRead("/api/settings-changes");
  const audit = useRead("/api/audit");
  const [selected, setSelected] = useState(null);
  const [error, setError] = useState("");
  async function open(id) {
    setError("");
    try { setSelected((await api(`/api/changes/${id}`)).change); } catch (e) { setError(e.message); }
  }
  function refresh() { changes.reload(); audit.reload(); }
  return <ContentLayout header={<Header variant="h1" actions={<Button onClick={refresh} iconName="refresh">{t("새로고침")}</Button>}>{TITLES["#/central/history"]}</Header>}><SpaceBetween size="l">
    {error && <Alert type="error">{error}</Alert>}
    {changes.error ? <ReadError error={changes.error} retry={changes.reload} /> : !changes.data ? <Spinner /> :
      <Table trackBy="id" wrapLines items={changes.data.items || []} header={<Header variant="h2">{t("최근 구성 변경")}</Header>} columnDefinitions={[
        // 줄바꿈을 켜고 칸마다 최소 폭을 준다. 전에는 작성자 ID 와 시각이 한 줄을 다 차지해 사유가 한 글자 폭으로 세로로 쌓였다.
        { id: "reason", header: t("변경 사유"), minWidth: 170, cell: r => <Button variant="inline-link" onClick={() => open(r.id)}>{r.reason}</Button> },
        { id: "status", header: t("저장 상태"), minWidth: 110, cell: r => statusLabel(r.status) },
        { id: "live", header: t("운영 반영"), minWidth: 115, cell: r => liveLabel(r.live_status) },
        { id: "author", header: t("작성자"), minWidth: 115, cell: r => r.created_by },
        { id: "time", header: t("작성 시각"), minWidth: 150, cell: r => fmtRecordedTime(r.created_at) },
      ]} empty={<Box>{t("구성 변경 기록이 없습니다.")}</Box>} />}
    {selected && <ChangeReview key={selected.id} change={selected} session={session} config={config} onUpdated={change => { setSelected(change); refresh(); }} />}
    {audit.error ? <ReadError error={audit.error} retry={audit.reload} /> : !audit.data ? <Spinner /> :
      <Table items={audit.data.items || []} trackBy="sequence" wrapLines header={<Header variant="h2">{t("최근 감사 기록")}</Header>} columnDefinitions={[
        { id: "time", header: t("시각"), cell: r => fmtRecordedTime(r.at) },
        { id: "actor", header: t("실행 사용자"), cell: r => r.actor },
        { id: "event", header: t("이벤트"), cell: r => r.event },
        { id: "detail", header: t("상세"), cell: r => <ExpandableSection headerText={t("기록 보기")}><Json value={r.detail} /></ExpandableSection> },
      ]} empty={<Box>{t("감사 기록이 없습니다.")}</Box>} />}
  </SpaceBetween></ContentLayout>;
}

// 수집 항목은 노드·수집기마다 한 줄이라 수백 줄이 된다. 한 화면에 다 그리면 페이지가 2만 px를 넘으므로 나눠서 보여 주고,
// 운영자가 먼저 봐야 하는 미확인 항목을 앞에 둔다.
const HEALTH_PAGE_SIZE = 25;
const NOWRAP = { whiteSpace: "nowrap" };
function HealthItems({ items }) {
  const [filter, setFilter] = useState("");
  const [page, setPage] = useState(1);
  const text = filter.trim().toLowerCase();
  const target = r => Object.entries(r.dimensions || {}).map(([key, value]) => `${key}: ${value}`).join(", ") || r.scope || "";
  const rows = items.filter(r => !text || `${r.label || r.query_id} ${target(r)}`.toLowerCase().includes(text))
    .map((r, index) => [r, index]).sort((a, b) => (a[0].status === "ok") - (b[0].status === "ok") || a[1] - b[1]).map(([r]) => r);
  const pages = Math.max(1, Math.ceil(rows.length / HEALTH_PAGE_SIZE));
  const current = Math.min(page, pages);
  return <Table items={rows.slice((current - 1) * HEALTH_PAGE_SIZE, current * HEALTH_PAGE_SIZE)} trackBy="key" wrapLines
    header={<Header variant="h2" counter={text ? `(${rows.length}/${items.length})` : `(${items.length})`} description={t("미확인 항목을 먼저 보여 줍니다.")}>{t("수집 항목")}</Header>}
    filter={<TextFilter filteringText={filter} filteringPlaceholder={t("항목 또는 대상으로 찾기")} filteringAriaLabel={t("수집 항목 찾기")}
      onChange={({ detail }) => { setFilter(detail.filteringText); setPage(1); }} countText={text ? t("{0}개", [rows.length]) : ""} />}
    pagination={<Pagination currentPageIndex={current} pagesCount={pages} onChange={({ detail }) => setPage(detail.currentPageIndex)}
      ariaLabels={{ nextPageLabel: t("다음 페이지"), previousPageLabel: t("이전 페이지"), pageLabel: n => t("{0}쪽", [n]) }} />}
    columnDefinitions={[
      { id: "label", header: t("항목"), minWidth: 150, cell: r => r.label || r.query_id },
      { id: "dimensions", header: t("대상"), minWidth: 180, cell: target },
      { id: "status", header: t("관측"), minWidth: 90, cell: r => <span style={NOWRAP}><StatusIndicator type={r.status === "ok" ? "success" : "pending"}>{r.status === "ok" ? t("확인") : t("미확인")}</StatusIndicator></span> },
      { id: "value", header: t("값"), minWidth: 110, cell: r => r.status === "ok" && r.value !== null ? <span style={NOWRAP}>{healthValue(r.value, r.unit)}</span> : "—" },
      { id: "reason", header: t("미확인 사유"), minWidth: 130, cell: r => r.unknown_reason || "—" },
      { id: "observed", header: t("원본 수집 시각"), minWidth: 150, cell: r => fmtRecordedTime(r.observed_at_utc, t("미확인")) },
    ]} empty={<Box>{text ? t("찾는 수집 항목이 없습니다.") : t("조회된 수집 항목이 없습니다.")}</Box>} />;
}

function Health({ source, connection }) {
  const { data, error, reload } = useRead("/api/platform-health");
  const waiting=source?.bound===false&&connection?.source==="none";
  return <ContentLayout header={<Header variant="h1" description={t("명시적으로 연결한 모니터링 저장소에서 수집기·노드·저장소 상태를 조회합니다.")} actions={<Button onClick={reload} iconName="refresh">{t("새로고침")}</Button>}>{TITLES["#/central/health"]}</Header>}>
    {error ? <ReadError error={error} retry={reload} /> : !data ? <Spinner /> : <SpaceBetween size="l">
      <Alert type={waiting ? "info" : data.status === "unavailable" || data.status === "unknown" || data.status === "partial" ? "warning" : "info"}>{waiting ? t("기본 배포(2장)가 끝나면 운영 수집 상태를 확인할 수 있습니다.") : data.coverage?.gate_note || data.coverage?.note || t("수집 시각과 각 항목의 관측 결과를 확인하세요. 미수집·조회 실패는 정상이나 0을 의미하지 않습니다.")}</Alert>
      <Container header={<Header variant="h2">{t("조회 범위")}</Header>}><ColumnLayout columns={3} variant="text-grid">
        <div><Box variant="awsui-key-label">{t("클러스터 · 리전")}</Box><Box>{data.origin?.cluster_name || t("미연결")} · {data.origin?.region || t("미지정")}</Box></div>
        <div><Box variant="awsui-key-label">{t("모니터링 출처")}</Box><Box>{data.origin?.endpoint_kind === "eks_prometheus" ? "EKS Prometheus" : data.origin?.endpoint_kind === "amp_query" ? "Amazon Managed Service for Prometheus" : t("미연결")}</Box><Box>{data.origin?.workspace_id || (data.origin?.prometheus_namespace ? `${data.origin.prometheus_namespace} / ${data.origin.prometheus_service}:${data.origin.prometheus_port}` : t("저장소 미지정"))}</Box>{data.origin?.connection_kind === "loopback_forward" && <Box>{t("콘솔 호스트의 로컬 포트 포워드 사용")}</Box>}</div>
        <div><Box variant="awsui-key-label">{t("조회 결과")}</Box><Box>{tx("확인 {0}개 · 미확인 {1}개", [data.coverage?.items_ok ?? 0, data.coverage?.items_unknown ?? 0])}</Box><Box>{fmtRecordedTime(data.updated_at, t("조회 시각 없음"))}</Box></div>
      </ColumnLayout></Container>
      {data.origin?.scope_basis === "configured_single_cluster_endpoint" && <Alert type="info">{data.origin.scope_note}</Alert>}
      {(data.findings || []).map(finding => <Alert key={finding.id} type={finding.severity === "unknown" ? "info" : "warning"} header={finding.title}><SpaceBetween size="s"><Box>{finding.statement}</Box>{(finding.recommended_check || []).map((check, index) => <Box key={index}>{check}</Box>)}</SpaceBetween></Alert>)}
      <HealthItems items={data.items || []} />
      <ExpandableSection headerText={t("조회 근거 전체")}><Json value={data} /></ExpandableSection>
    </SpaceBetween>}
  </ContentLayout>;
}
