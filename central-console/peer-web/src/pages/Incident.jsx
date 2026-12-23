// 조사 상세: 머리(상태·대상) + 탭(조사 타임라인 / 근본 원인 / 조치 계획 / 리포트).
// 진행 중에는 SSE 스트림으로 받아 React 가 바뀐 부분만 다시 그린다 (화면 깜박임 없음)
import { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ContentLayout from "@cloudscape-design/components/content-layout";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Tabs from "@cloudscape-design/components/tabs";
import { api, stream } from "../api.js";
import { ENGINE_LABEL, fmtTime, isRunning, shortTarget, statusOf } from "../format.js";
import Markdown from "../markdown.jsx";
import Timeline from "../components/Timeline.jsx";
import RootCause from "../components/RootCause.jsx";
import Mitigation from "../components/Mitigation.jsx";
import { t as tr } from "../i18n.js";
import { tx as trx } from "../i18n-jsx.js";

// 탭 내용만 스크롤되는 영역. 화면 위쪽(상단 바·조사 요약·탭 이름)은 고정되고, 높이는 창 크기에 맞춰 다시 계산한다
function ScrollPane({ children }) {
  const ref = useRef(null);
  const [height, setHeight] = useState(null);
  useEffect(() => {
    const fit = () => {
      if (!ref.current) return;
      const top = ref.current.getBoundingClientRect().top + window.scrollY;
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
  const refresh = useCallback(() => api(`/api/incidents/${id}`).then(setData).catch((e) => setError(e.message)), [id]);

  useEffect(() => {
    const ac = new AbortController();
    let stopped = false;
    (async () => {
      let d;
      try { d = await api(`/api/incidents/${id}`); setData(d); } catch (e) { setError(e.message); return; }
      if (!isRunning(d.meta)) return;
      let failures = 0;
      while (!stopped) {
        let ended = false;
        setLive(true);
        try {
          await stream(`/api/incidents/${id}/stream`, (ev, payload) => {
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
            const x = await api(`/api/incidents/${id}`).catch(() => null);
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

  return { data, error, live, refresh };
}

function download(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export default function Incident({ id, notify, onChanged }) {
  const { data, error, live, refresh } = useIncident(id);
  const [tab, setTab] = useState("timeline");
  const prevStatus = useRef(null);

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

  return (
    <ContentLayout
      header={
        <SpaceBetween size="m">
          <Header
            variant="h1"
            description={tr("{0}가 {1}에 시작 · {2}", [signal.source === "console" || signal.source === "manual" ? tr("사용자") : signal.source || "-", fmtTime(meta.started_at), (signal.requested_by || "").split("/").pop() || "-"])}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                {data.report_md && <CopyToClipboard variant="button" textToCopy={data.report_md} copyButtonText={tr("리포트 복사")} copySuccessText={tr("복사했습니다")} copyErrorText={tr("복사 실패")} />}
                {data.report_md && <Button iconName="download" onClick={() => download(`${id}.md`, data.report_md)}>{tr("다운로드")}</Button>}
                <Button iconName="refresh" ariaLabel={tr("새로고침")} onClick={refresh} />
              </SpaceBetween>
            }
          >
            {trx("조사 {0}", [id])}
          </Header>
          <SpaceBetween direction="horizontal" size="m" alignItems="center">
            <StatusIndicator type={st.type}>{st.label}</StatusIndicator>
            {live && <Badge color="blue">LIVE</Badge>}
            <Box variant="span"><Box variant="span" color="text-body-secondary">{tr("대상")} </Box><Box variant="code">{shortTarget(t.target_id)}</Box></Box>
            <Box variant="span" color="text-body-secondary">{ENGINE_LABEL[t.engine] || t.engine} {t.engine_version}</Box>
            <Box variant="span"><Box variant="span" color="text-body-secondary">writer </Box><Box variant="code">{t.writer_instance || t.primary_node || "-"}</Box></Box>
            {t.grade && <Badge color={t.grade === "gold" ? "severity-high" : "grey"}>{t.grade.toUpperCase()}</Badge>}
          </SpaceBetween>
          {waiting && (
            <Alert type="warning" header={tr("승인 요청이 있습니다")}
              action={<Button onClick={() => setTab("mitigation")}>{tr("조치 계획에서 승인")}</Button>}>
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
          { id: "timeline", label: tr("조사 타임라인"), content: <ScrollPane><Timeline data={data} live={live} notify={notify} onAsked={refresh} /></ScrollPane> },
          { id: "rootcause", label: tr("근본 원인"), content: <ScrollPane><RootCause data={data} /></ScrollPane> },
          { id: "mitigation", label: waiting ? tr("조치 계획 · 승인 대기") : tr("조치 계획"), content: <ScrollPane><Mitigation data={data} notify={notify} onDecided={refresh} /></ScrollPane> },
          {
            id: "report", label: tr("리포트"), disabled: !data.report_md,
            content: data.report_md ? <ScrollPane><Box padding={{ top: "s" }}><Markdown text={data.report_md} /></Box></ScrollPane> : null,
          },
        ]}
      />
    </ContentLayout>
  );
}
