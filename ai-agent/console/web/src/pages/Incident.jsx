// 조사 상세: 요약 / 조사 타임라인 / 근본원인 / 완화계획 / 검토.
// 진행 중에는 SSE 스트림으로 받아 React 가 바뀐 부분만 다시 그린다 (화면 깜박임 없음)
import { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ButtonDropdown from "@cloudscape-design/components/button-dropdown";
import ContentLayout from "@cloudscape-design/components/content-layout";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Tabs from "@cloudscape-design/components/tabs";
import { api, stream } from "../api.js";
import { ENGINE_LABEL, fmtTime, isRunning, shortTarget, statusOf } from "../format.js";
import Timeline from "../components/Timeline.jsx";
import RootCause from "../components/RootCause.jsx";
import Mitigation from "../components/Mitigation.jsx";
import InvestigationSummary from "../components/InvestigationSummary.jsx";
import InvestigationReview from "../components/InvestigationReview.jsx";
import { postcheckPending } from "../components/PostCheck.jsx";
import { investigationStartHref } from "../investigation-guidance.js";
import { appWording, incidentRecommendations, isApplicationTarget, serviceHref, serviceOfTarget } from "../appsignals-model.js";
import { t as tr } from "../i18n.js";
import { tx as trx } from "../i18n-jsx.js";

// 탭 내용만 스크롤되는 영역. 화면 위쪽(상단 바·조사 요약·탭 이름)은 고정되고, 높이는 창 크기에 맞춰 다시 계산한다
function ScrollPane({ children }) {
  const ref = useRef(null);
  const [height, setHeight] = useState(null);
  useEffect(() => {
    const fit = () => {
      if (!ref.current) return;
      const top = ref.current.getBoundingClientRect().top;
      setHeight(Math.max(320, window.innerHeight - top - 24));
    };
    fit();
    window.addEventListener("resize", fit);
    const ro = new ResizeObserver(fit);   // 승인 알림 등으로 위쪽 높이가 바뀔 때
    if (ref.current?.parentElement) ro.observe(document.body);
    return () => { window.removeEventListener("resize", fit); ro.disconnect(); };
  }, []);
  return <div ref={ref} className="tab-scroll" style={height ? { maxBlockSize: height } : undefined}>{children}</div>;
}

function useIncident(id) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [live, setLive] = useState(false);
  const activeId = useRef(id);
  activeId.current = id;
  const refresh = useCallback(() => api(`/api/incidents/${id}`).then((d) => {
    if (activeId.current === id) { setData(d); setError(null); }
  }).catch((e) => { if (activeId.current === id) setError(e.message); }), [id]);

  useEffect(() => {
    const ac = new AbortController();
    let stopped = false;
    setData(null);
    setError(null);
    setLive(false);
    (async () => {
      let d;
      try { d = await api(`/api/incidents/${id}`); if (stopped) return; setData(d); } catch (e) { if (!stopped) setError(e.message); return; }
      if (!isRunning(d.meta)) return;
      let failures = 0;
      while (!stopped) {
        let ended = false;
        setLive(true);
        try {
          await stream(`/api/incidents/${id}/stream`, (ev, payload) => {
            if (stopped || activeId.current !== id) return;
            if (ev === "incident") { failures = 0; setData(payload); }
            else if (ev === "end") ended = true;
          }, { signal: ac.signal });
        } catch {
          if (stopped) return;
          failures += 1;
        }
        if (ended) break;
        if (failures >= 3) {           // 스트림이 안 되면 4초 폴링
          while (!stopped) {
            await new Promise((r) => setTimeout(r, 4000));
            if (stopped) break;
            const x = await api(`/api/incidents/${id}`).catch(() => null);
            if (stopped || activeId.current !== id) break;
            if (x) setData(x);
            if (x && !isRunning(x.meta)) break;
          }
          break;
        }
        await new Promise((r) => setTimeout(r, 1000 * failures));
      }
      if (!stopped) { setLive(false); refresh(); }
    })();
    return () => { stopped = true; ac.abort(); };
  }, [id, refresh]);

  // 승인 후 조치 후 확인이 끝날 때까지 5초마다 다시 읽는다 (스트림이 이미 끝난 화면에서도 결과가 저절로 나오도록).
  //   상한 10분: 실행·60초 재점검·에이전트 확인을 합쳐도 보통 5분 안에 끝난다
  const pending = !live && postcheckPending(data);
  useEffect(() => {
    if (!pending) return undefined;
    const until = Date.now() + 10 * 60 * 1000;
    const t = setInterval(() => { if (Date.now() > until) clearInterval(t); else refresh(); }, 5000);
    return () => clearInterval(t);
  }, [pending, refresh]);

  return { data, error, live, refresh };
}

// 같은 시간대의 AWS 콘솔 화면 바로가기 (server.console_links). DBA 가 늘 보던 화면에서 에이전트 근거를 대조한다
function ConsoleLinks({ links }) {
  const items = (links?.links || []).map((l) => ({
    id: l.id, text: l.label, href: l.href, external: true, externalIconAriaLabel: tr("(새 창)"),
    description: l.time_in_url ? tr("조사 시간대로 열림") : tr("시간대는 화면에서 직접 선택"),
  }));
  if (!items.length) return null;
  const w = links.window || {};
  return (
    <ButtonDropdown items={items} expandToViewport
      ariaLabel={tr("AWS 콘솔에서 확인")}
      >{tr("AWS 콘솔에서 확인 ({0} ~ {1})", [fmtTime(w.start), fmtTime(w.end)])}</ButtonDropdown>
  );
}

function download(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// 계획이 없는 애플리케이션 조사: 판정 단계의 권고를 그대로 보여 준다 (실행·승인 단계 없음)
const RISK_COLOR = { HIGH: "severity-high", MEDIUM: "severity-medium", LOW: "severity-low" };

export function Recommendations({ items }) {
  return (
    <SpaceBetween size="m">
      <Alert type="info" header={tr("권고만 제시합니다")}>
        {tr("애플리케이션 조사는 원인과 권고까지만 제시합니다. 에이전트가 실행하는 조치나 승인 단계는 없습니다. 데이터베이스 쪽 확인이 필요하면 해당 DB 대상으로 조사를 따로 시작하세요.")}
      </Alert>
      {items.map((r, i) => (
        <div key={i} className="rec-card">
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Box variant="h4">{i + 1}. {r.title || tr("권고")}</Box>
            {!!r.risk && <Badge color={RISK_COLOR[r.risk] || "grey"}>{trx("위험도 {0}", [r.risk])}</Badge>}
          </SpaceBetween>
          {!!r.detail && <p>{r.detail}</p>}
        </div>
      ))}
    </SpaceBetween>
  );
}

export default function Incident({ id, notify, onChanged }) {
  const { data, error, live, refresh } = useIncident(id);
  const [tab, setTab] = useState("summary");
  const prevStatus = useRef(null);
  useEffect(() => { setTab("summary"); prevStatus.current = null; }, [id]);

  useEffect(() => {
    const st = data?.meta?.status;
    if (st && prevStatus.current && st !== prevStatus.current) onChanged?.();
    prevStatus.current = st;
  }, [data?.meta?.status, onChanged]);

  if (error) return <Alert type="error" header={tr("조사를 불러오지 못했습니다")}>{error}</Alert>;
  if (!data) return <Box textAlign="center" padding="xxl"><Spinner size="large" /></Box>;

  const meta = data.meta || {};
  const t = meta.target || {};
  const st = statusOf(meta.status);
  const waiting = data.approval?.state === "WAITING";
  const signal = meta.signal || {};
  const application = isApplicationTarget(t);
  const recommendations = incidentRecommendations(data);
  const startHref = meta.status === "Data insufficient" && !live ? investigationStartHref(t) : null;

  return (
    <ContentLayout
      header={
        <SpaceBetween size="m">
          <Link href="#/investigations">{tr("← 조사 목록으로")}</Link>
          <Header
            variant="h1"
            description={tr("{0} · {1} · {2} 시작", [id, signal.source === "console" || signal.source === "manual" ? tr("사용자") : signal.source || "-", fmtTime(meta.started_at)])}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                {startHref && <Button href={startHref}>{tr("다시 조사 시작")}</Button>}
                <ConsoleLinks links={data.console_links} />
                {data.report_md && <CopyToClipboard variant="button" textToCopy={data.report_md} copyButtonText={tr("리포트 복사")} copySuccessText={tr("복사했습니다")} copyErrorText={tr("복사 실패")} />}
                {data.report_md && <Button iconName="download" onClick={() => download(`${id}.md`, data.report_md)}>{tr("다운로드")}</Button>}
                <Button iconName="refresh" ariaLabel={tr("새로고침")} onClick={refresh} />
              </SpaceBetween>
            }
          >
            {trx("{0} 인시던트 조사", [shortTarget(t.target_id) || "DB"])}
          </Header>
          <SpaceBetween direction="horizontal" size="m" alignItems="center">
            <StatusIndicator type={st.type}>{appWording(t, `status:${meta.status}`, st.label)}</StatusIndicator>
            {live && <Badge color="blue">LIVE</Badge>}
            <Box variant="span"><Box variant="span" color="text-body-secondary">{tr("대상")} </Box><Box variant="code">{shortTarget(t.target_id)}</Box></Box>
            <Box variant="span" color="text-body-secondary">{ENGINE_LABEL[t.engine] || t.engine} {t.engine_version}</Box>
            {application
              ? <Box variant="span"><Box variant="span" color="text-body-secondary">{tr("서비스")} </Box><Link href={serviceHref(serviceOfTarget(t))}>{serviceOfTarget(t) || "-"}</Link><Box variant="span" color="text-body-secondary"> · {t.environment || tr("환경 미기록")}</Box></Box>
              : <Box variant="span"><Box variant="span" color="text-body-secondary">writer </Box><Box variant="code">{t.writer_instance || t.primary_node || "-"}</Box></Box>}
            {t.grade && <Badge color={t.grade === "gold" ? "severity-high" : "grey"}>{t.grade.toUpperCase()}</Badge>}
          </SpaceBetween>
          {waiting && (
            <Alert type="warning" header={tr("승인 요청이 있습니다")}
              action={<Button onClick={() => setTab("mitigation")}>{tr("완화계획에서 승인")}</Button>}>
              {trx("만료 {0} · 승인한 단계만 실행됩니다", [fmtTime(data.approval.expires_at)])}
            </Alert>
          )}
        </SpaceBetween>
      }
    >
      <Tabs
        activeTabId={tab}
        onChange={({ detail }) => setTab(detail.activeTabId)}
        tabs={[
          { id: "summary", label: tr("요약"), content: <ScrollPane><InvestigationSummary key={id} data={data} onNavigate={setTab} /></ScrollPane> },
          { id: "timeline", label: tr("조사 타임라인"), content: <ScrollPane><Timeline data={data} live={live} notify={notify} onAsked={refresh} /></ScrollPane> },
          { id: "rootcause", label: tr("근본원인"), content: <ScrollPane><RootCause data={data} /></ScrollPane> },
          { id: "mitigation", label: application ? tr("권고") : tr("완화계획"), content: <ScrollPane>
            {recommendations.length ? <Recommendations items={recommendations} /> : <Mitigation key={id} data={data} notify={notify} onDecided={refresh} />}
          </ScrollPane> },
          { id: "review", label: tr("검토"), content: <ScrollPane><InvestigationReview data={data} /></ScrollPane> },
        ]}
      />
    </ContentLayout>
  );
}
