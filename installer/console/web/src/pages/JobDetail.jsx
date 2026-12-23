import React, { useEffect, useRef, useState } from "react";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Container from "@cloudscape-design/components/container";
import SpaceBetween from "@cloudscape-design/components/space-between";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Button from "@cloudscape-design/components/button";
import Toggle from "@cloudscape-design/components/toggle";
import Alert from "@cloudscape-design/components/alert";
import Table from "@cloudscape-design/components/table";
import { api, go } from "../api.js";
import { addonPath, addonOfJob } from "../install-state.js";
import { startPolling } from "../polling.js";
import StateBadge from "../components/StateBadge.jsx";
import { formatLocalTime } from "../time.js";
import { RESUME_KEY } from "./Wizard.jsx";
import { t, getLang } from "../i18n.js";

// 영어 상태 문구("Succeeded")는 한국어("성공")보다 길다: 아이콘과 한 줄에 놓이게 결과 칸을 넓힌다
const EN = getLang() === "en";

// 로그는 2초마다 이어 받는다 (offset). 실행이 끝나면 멈춘다
export default function JobDetail({ id, notify, clearNotify }) {
  const [job, setJob] = useState(null);
  const [log, setLog] = useState("");
  const [follow, setFollow] = useState(true);
  const offset = useRef(0);
  const pre = useRef(null);
  useEffect(() => {
    offset.current = 0;
    setLog("");
    setJob(null);
    const key = `job-connection:${id}`;
    const stop = startPolling({
      read: () => Promise.all([api(`/api/jobs/${id}`), api(`/api/jobs/${id}/log?offset=${offset.current}`)]),
      onData: ([j, l]) => {
        setJob(j);
        if (l.text) { setLog((x) => (x + l.text).slice(-400000)); offset.current = l.next; }
      },
      onRecovered: () => clearNotify(key),
      onTransientError: () => notify("warning", t("진행 상태와 로그에 다시 연결하는 중입니다. 현재 화면은 마지막으로 확인한 결과입니다."), { key }),
      onError: (error) => notify("error", error.message, { key }),
      shouldContinue: ([j, l]) => j.status === "running" || j.status === "cancelling" || Boolean(l.text),
    });
    return () => {
      stop();
      clearNotify(key);
    };
  }, [id, notify, clearNotify]);
  useEffect(() => { if (follow && pre.current) pre.current.scrollTop = pre.current.scrollHeight; }, [log, follow]);
  const cancel = () => api(`/api/jobs/${id}/cancel`, { body: {} }).then(setJob).catch((e) => notify("error", e.message));
  const cluster = job?.meta?.clusters?.length === 1 ? job.meta.clusters[0] : "";
  const scoped = (path) => cluster ? `${path}?cluster=${encodeURIComponent(cluster)}` : path;
  return (
    <ContentLayout header={<Header variant="h1" actions={job?.status === "running" && <Button onClick={cancel}>{t("취소")}</Button>}>{job?.title || id}</Header>}>
      <SpaceBetween size="l">
        <Container>
          <KeyValuePairs columns={4} items={[
            { label: t("상태"), value: <StateBadge state={job?.status} /> },
            { label: t("마지막 단계"), value: job?.status === "succeeded" ? t("완료") : job?.step || "-" },
            { label: t("시작"), value: formatLocalTime(job?.started) },
            { label: t("종료"), value: formatLocalTime(job?.ended) },
            { label: t("종료 코드"), value: job?.exit_code ?? "-" },
          ]} />
        </Container>
        {job?.result && <Container header={<Header variant="h2">{t("실행 결과")}</Header>}>
          <SpaceBetween size="m">
            {/* 성공했지만 경고 항목이 있으면 (자동 발견 수집기가 DB 에 접속하지 못함) 초록이 아니라 경고 색으로 보여 준다 */}
            <Alert type={job.result.status !== "succeeded" ? "error"
              : (job.result.checks || []).some((r) => r.status === "warning") ? "warning" : "success"}>{job.result.summary}</Alert>
            <Table wrapLines items={job.result.checks || []} empty={t("완료된 점검이 없습니다.")}
              columnDefinitions={[
                { id: "name", header: t("점검"), width: 280, minWidth: 180, cell: (r) => r.name },
                { id: "status", header: t("결과"), width: EN ? 150 : 110, minWidth: EN ? 140 : 100, cell: (r) => <StateBadge state={r.status === "passed" ? "succeeded" : r.status === "warning" ? "warning" : "failed"} /> },
                { id: "detail", header: t("확인 내용"), cell: (r) => r.detail || "-" },
              ]} />
          </SpaceBetween>
        </Container>}
        {/* 끝난 작업 다음에 갈 곳. 계정 만들기와 검증(dry-run)은 아직 설치한 것이 없으므로 설치 현황 대신 이어서 할 화면을 보여 준다 */}
        {job && !["running", "cancelling"].includes(job.status) && <SpaceBetween direction="horizontal" size="s">
          {job.kind === "monitoring-user" && <Button onClick={() => go("/accounts")}>{t("모니터링 계정 더 만들기")}</Button>}
          {["monitoring-user", "deploy-dry-run"].includes(job.kind)
            ? <Button variant={job.status === "succeeded" ? "primary" : "normal"} onClick={() => {
                if (job.kind === "deploy-dry-run") sessionStorage.setItem(RESUME_KEY, "review");
                go("/wizard");
              }}>{t("기본 배포 마법사로 돌아가기")}</Button>
            : <Button onClick={() => go("/installations")}>{t("설치 현황 확인")}</Button>}
          {job.meta?.addon && <Button onClick={() => go(addonPath(addonOfJob(job.meta), cluster))}>{t("애드온으로 돌아가기")}</Button>}
          {["app-signals", "app-registration"].includes(job.meta?.addon) &&
            <Button onClick={() => go(scoped("/apps"))}>{t("앱 등록 및 보고 확인")}</Button>}
        </SpaceBetween>}
        <Container header={<Header variant="h2" actions={<Toggle checked={follow} onChange={({ detail }) => setFollow(detail.checked)}>{t("끝까지 따라가기")}</Toggle>}>{t("로그")}</Header>}>
          <pre ref={pre} className="joblog">{log || t("로그를 기다리는 중…")}</pre>
        </Container>
      </SpaceBetween>
    </ContentLayout>
  );
}
