// 애플리케이션 (Application Signals): 서비스 · 의존성 · SLO · 트레이스.
// 조회 탭은 /api/appsignals/* 만 쓰므로 AI 스택(워크플로·Journal)이 없어도 동작한다. 조사 시작만 AI 스택이 필요하다.
// 탭마다 필요한 것만 조회한다. 화면 조각(components/appsignals)은 받은 값만 그리고, 여기서 조회·갱신·요청을 맡는다.
import { useCallback, useEffect, useState } from "react";
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Tabs from "@cloudscape-design/components/tabs";
import { api } from "../api.js";
import { navigate } from "../shell-model.js";
import {
  APPSIGNALS_TABS, activeTab, detailTabHref, healthPath, investigateBody, investigateError, investigateResult, mergeMaps, overviewPath,
  overviewState, servicePath, traceQuery, tracePath, tracesPath,
} from "../appsignals-model.js";
import DependencyMap from "../components/appsignals/DependencyMap.jsx";
import ServiceDetail from "../components/appsignals/ServiceDetail.jsx";
import ServiceTable, { Prerequisites, RequestError, SectionErrors } from "../components/appsignals/ServiceTable.jsx";
import SloTable from "../components/appsignals/SloTable.jsx";
import TraceList from "../components/appsignals/TraceList.jsx";
import TraceWaterfall from "../components/appsignals/TraceWaterfall.jsx";
import { t, getLang } from "../i18n.js";

const OVERVIEW_REFRESH_MS = 30000;
const HEALTH_REFRESH_MS = 30000;
const MAP_SERVICES = 8;

// 경로 하나를 읽는다. 이전 요청이 끝난 뒤에 다음 갱신을 예약하고, 화면을 떠나면 취소한다.
// 갱신에 실패해도 마지막으로 받은 값은 남겨 두고 오류를 함께 알린다 (경로가 바뀌거나 없어지면 이전 값은 버린다).
const NO_RESOURCE = { path: null, data: null, error: null, loading: false, at: 0 };

function useResource(path, intervalMs = 0) {
  const [state, setState] = useState(NO_RESOURCE);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!path) {
      // 조회를 멈춘 동안 받은 값을 남겨 두면, 같은 경로를 다시 조회할 때 그 옛 값이 먼저 보인다
      setState((s) => (s.path === null ? s : NO_RESOURCE));
      return undefined;
    }
    const ac = new AbortController();
    let stopped = false;
    let timer;
    const load = async () => {
      setState((s) => (s.path === path ? { ...s, loading: true } : { path, data: null, error: null, loading: true, at: 0 }));
      try {
        const data = await api(path, { signal: ac.signal });
        if (!stopped) setState({ path, data, error: null, loading: false, at: Date.now() });
      } catch (error) {
        if (!stopped && error.name !== "AbortError") setState((s) => ({ ...s, path, error, loading: false }));
      } finally {
        if (!stopped && intervalMs) timer = setTimeout(load, intervalMs);
      }
    };
    load();
    return () => { stopped = true; clearTimeout(timer); ac.abort(); };
  }, [path, intervalMs, revision]);
  const reload = useCallback(() => setRevision((r) => r + 1), []);
  const current = path && state.path === path ? state : { data: null, error: null, loading: !!path, at: 0 };
  return { data: current.data, error: current.error, loading: current.loading, at: current.at, reload };
}

// 조사 시작 (경로 10). 성공하면 인시던트 화면으로 이동하고 true 를 돌려준다.
function useInvestigate(notify) {
  const [busy, setBusy] = useState(false);
  const start = useCallback(async (service, symptom) => {
    setBusy(true);
    try {
      const result = investigateResult(await api("/api/appsignals/investigate", { method: "POST", body: { ...investigateBody(service, symptom), language: getLang() } }));
      notify(result.type, result.message);
      navigate(result.href);
      return true;
    } catch (error) {
      notify("error", investigateError(error));
      return false;
    } finally {
      setBusy(false);
    }
  }, [notify]);
  return { busy, start };
}

function ServicesTab({ overview, minutes, onMinutes }) {
  const [auto, setAuto] = useState(true);
  // 자동 갱신은 이 탭이 보일 때만 (상위의 조회는 한 번, 여기서 주기적으로 다시 부른다)
  const { reload } = overview;
  useEffect(() => {
    if (!auto) return undefined;
    const t = setInterval(reload, OVERVIEW_REFRESH_MS);
    return () => clearInterval(t);
  }, [auto, reload]);
  return <ServiceTable overview={overview.data} error={overview.error} loading={overview.loading} onRetry={overview.reload}
    minutes={minutes} onMinutes={onMinutes} auto={auto} onAuto={setAuto} />;
}

function ServiceTab({ name, minutes, ready, agentError, deploymentPending, notify, openStartForm }) {
  const detail = useResource(servicePath(name, minutes));
  const health = useResource(healthPath(name), HEALTH_REFRESH_MS);
  const investigate = useInvestigate(notify);
  return <ServiceDetail name={name} detail={detail.data} error={detail.error} loading={detail.loading} onRetry={detail.reload}
    health={health.data} healthError={health.error} healthLoading={health.loading} onHealthRetry={health.reload}
    ready={ready} agentError={agentError} deploymentPending={deploymentPending} busy={investigate.busy} onInvestigate={investigate.start} openStartForm={openStartForm} />;
}

// 의존성 탭: 보고된 서비스(최대 8개)의 상세를 읽어 지도를 하나로 합친다. 일부가 실패해도 나머지는 그린다.
function DependenciesTab({ overview, minutes }) {
  const state = overviewState(overview.data, overview.error);
  const names = (overview.data?.services || []).map((s) => s.service).slice(0, MAP_SERVICES);
  const key = names.join(",");
  const [result, setResult] = useState({ key: null, maps: [], failed: [], loading: false });
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!key) return undefined;
    let stopped = false;
    const ac = new AbortController();
    setResult((r) => ({ ...(r.key === key ? r : { key, maps: [], failed: [] }), loading: true }));
    Promise.allSettled(key.split(",").map((n) => api(servicePath(n, minutes), { signal: ac.signal }))).then((rows) => {
      if (stopped) return;
      setResult({
        key, loading: false,
        maps: rows.filter((r) => r.status === "fulfilled").map((r) => r.value.map),
        failed: rows.map((r, i) => (r.status === "rejected" ? { scope: key.split(",")[i], error: r.reason?.code === "internal" ? "" : String(r.reason?.message || "") } : null)).filter(Boolean),
      });
    });
    return () => { stopped = true; ac.abort(); };
  }, [key, minutes, revision]);
  const retry = () => { overview.reload(); setRevision((r) => r + 1); };

  if (state.kind === "loading") return <Box textAlign="center" padding="xxl"><Spinner size="large" /> {t("서비스 목록을 불러오는 중")}</Box>;
  if (state.kind === "error") return <RequestError error={overview.error} view={state} onRetry={overview.reload} busy={overview.loading} header={t("서비스 목록을 불러오지 못했습니다")} />;
  if (state.kind !== "ok") return <Prerequisites state={state} onRetry={overview.reload} busy={overview.loading} />;
  const current = result.key === key ? result : { maps: [], failed: [], loading: true };
  return (
    <SpaceBetween size="m">
      <SectionErrors errors={current.failed} onRetry={retry} busy={current.loading} />
      <Container header={<Header variant="h2"
        description={t("서비스 {0}개가 최근 {1}분 동안 호출한 대상 · 관측된 호출만 표시 · 서비스를 누르면 상세로 이동", [names.length, minutes])}>
        {t("서비스 의존성 지도")}
      </Header>}>
        {current.loading && !current.maps.length
          ? <Box color="text-body-secondary"><Spinner /> {t("의존성을 불러오는 중")}</Box>
          : <DependencyMap map={mergeMaps(current.maps)} />}
      </Container>
      <Box color="text-body-secondary" fontSize="body-s">
        {t("숫자는 호출 수, 붉은 선은 그 호출에서 5xx 가 관측된 구간입니다. 데이터베이스·캐시는 호출한 서비스 쪽에서 본 이름입니다.")}
      </Box>
    </SpaceBetween>
  );
}

function SloTab() {
  const slos = useResource("/api/appsignals/slos");
  return <SloTable data={slos.data} error={slos.error} loading={slos.loading} onRetry={slos.reload} />;
}

function TracesTab({ overview, hash }) {
  const names = (overview.data?.services || []).map((s) => s.service);
  const [query, setQuery] = useState(() => traceQuery(hash));
  // 서비스를 고르지 않았으면 조사 가능한 서비스(없으면 첫 서비스)부터 보여 준다
  const preferred = (overview.data?.services || []).find((s) => s.investigable)?.service || names[0] || "";
  const service = query.service || preferred;
  const traces = useResource(tracesPath({ ...query, service }));
  const state = overviewState(overview.data, overview.error);
  if (state.kind === "no_cluster") return <Prerequisites state={state} />;
  return (
    <SpaceBetween size="m">
      {state.kind === "error" && <RequestError error={overview.error} view={state} onRetry={overview.reload} busy={overview.loading} header={t("서비스 목록을 불러오지 못했습니다")} />}
      <TraceList services={names.includes(service) || !service ? names : [service, ...names]} service={service}
        filter={query.filter} minutes={query.minutes} onChange={setQuery}
        data={traces.data} error={traces.error} loading={traces.loading} onRetry={traces.reload} />
    </SpaceBetween>
  );
}

function TraceTab({ id }) {
  const trace = useResource(tracePath(id));
  return <TraceWaterfall id={id} trace={trace.data} error={trace.error} loading={trace.loading} onRetry={trace.reload} />;
}

export default function AppSignals({ route, notify, agentReady = false, agentError = "", deploymentPending = false }) {
  const sub = route?.sub || "services";
  const tab = activeTab(sub);
  const [minutes, setMinutes] = useState(60);
  // 서비스 목록은 서비스·의존성·트레이스 탭이 함께 쓴다. 클러스터가 없으면 서버는 AWS 를 조회하지 않는다.
  const needsOverview = ["services", "dependencies", "traces"].includes(sub);
  const overview = useResource(needsOverview ? overviewPath(minutes) : null);
  // 조사 시작 가능 여부: 서버가 알려 준 값(investigate_ready)이 있으면 그것, 없으면 공통 셸의 AI 연결 상태
  const ready = overview.data ? !!overview.data.investigate_ready : !!agentReady;

  let body;
  if (sub === "service") body = <ServiceTab key={route.id} name={route.id} minutes={minutes} ready={ready} agentError={agentError} deploymentPending={deploymentPending} notify={notify} openStartForm={route.hash.endsWith("?start=1")} />;
  else if (sub === "trace") body = <TraceTab key={route.id} id={route.id} />;
  else if (sub === "dependencies") body = <DependenciesTab overview={overview} minutes={minutes} />;
  else if (sub === "slo") body = <SloTab />;
  else if (sub === "traces") body = <TracesTab overview={overview} hash={route.hash} />;
  else body = <ServicesTab overview={overview} minutes={minutes} onMinutes={setMinutes} />;

  return (
    <ContentLayout header={
      <Header variant="h1"
        description={t("Application Signals 가 수집한 서비스 지표·의존성·SLO·트레이스를 보고, 서비스 단위로 AI 조사를 시작합니다. 표시 시각은 KST 입니다.")}>
        {t("애플리케이션 (Application Signals)")}
      </Header>}>
      {/* 상세 화면에서 선택된 탭(서비스·트레이스)을 다시 누르면 목록으로 돌아간다. Tabs 는 선택된 탭의 클릭을 onChange 로 알리지 않는다 */}
      <div onClick={(event) => {
        const href = detailTabHref(sub, event.target.closest?.('[role="tab"]')?.getAttribute("href"));
        if (href) navigate(href);
      }}>
        <Tabs
          activeTabId={tab}
          ariaLabel={t("애플리케이션 화면 탭")}
          onChange={({ detail }) => navigate(detail.activeTabHref || APPSIGNALS_TABS.find((t) => t.id === detail.activeTabId)?.href || "#/appsignals")}
          tabs={APPSIGNALS_TABS.map((t) => ({ id: t.id, label: t.label, href: t.href, content: t.id === tab ? body : null }))}
        />
      </div>
    </ContentLayout>
  );
}
