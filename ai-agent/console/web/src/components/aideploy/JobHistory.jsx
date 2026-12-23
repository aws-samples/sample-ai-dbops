// AI 스택 배포·제거 작업 기록 (최근 50건). 진행 중인 작업이 있는 동안에만 5초마다 다시 읽는다.
import { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Button from "@cloudscape-design/components/button";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import { startPolling } from "@installer-ui/polling.js";
import StateBadge from "@installer-ui/components/StateBadge.jsx";
import { api } from "../../api.js";
import { fmtTime } from "../../format.js";
import { AI_DEPLOY_API, AI_DEPLOY_HREF, STATUS_INTERVAL_MS, errorText, jobHref, jobIsActive, jobTitle } from "../../ai-deploy-model.js";
import { t } from "../../i18n.js";

export function JobTable({ jobs, loading = false, error = null, stale = false, onRefresh }) {
  return (
    <SpaceBetween size="m">
      {error && <Alert type="error" header={t("작업 기록을 불러오지 못했습니다")}>{errorText(error)}</Alert>}
      {stale && <Alert type="warning">{t("작업 기록을 다시 불러오는 중입니다. 현재 목록은 마지막으로 확인한 결과입니다.")}</Alert>}
      <Table variant="container" wrapLines loading={loading} loadingText={t("작업 기록을 불러오는 중")} items={jobs || []} trackBy="id"
        empty={t("아직 실행한 배포·제거 작업이 없습니다.")}
        header={<Header variant="h2" counter={jobs ? `(${jobs.length})` : ""}
          actions={<SpaceBetween direction="horizontal" size="xs">
            <Button iconName="refresh" ariaLabel={t("작업 기록 새로 고침")} onClick={onRefresh} />
            <Button href={AI_DEPLOY_HREF.status}>{t("배포 상태")}</Button>
          </SpaceBetween>}>{t("작업 기록")}</Header>}
        columnDefinitions={[
          { id: "title", header: t("작업"), cell: (j) => <Link href={jobHref(j.id)}>{jobTitle(j)}</Link> },
          { id: "status", header: t("상태"), cell: (j) => <StateBadge state={j.status} /> },
          { id: "step", header: t("마지막 단계"), cell: (j) => j.step || "-" },
          { id: "started", header: t("시작"), cell: (j) => (j.started ? fmtTime(j.started) : "-") },
          { id: "ended", header: t("종료"), cell: (j) => (j.ended ? fmtTime(j.ended) : "-") },
          { id: "by", header: t("요청자"), cell: (j) => j.by || "-" },
        ]} />
    </SpaceBetween>
  );
}

export default function JobHistory() {
  const [jobs, setJobs] = useState(null);
  const [error, setError] = useState(null);
  const [stale, setStale] = useState(false);
  const stop = useRef(null);
  const load = useCallback(() => {
    stop.current?.();
    setError(null);
    stop.current = startPolling({
      read: () => api(AI_DEPLOY_API.jobs),
      onData: (data) => setJobs(data.jobs || []),
      onRecovered: () => setStale(false),
      onTransientError: () => setStale(true),
      onError: (e) => { setStale(false); setError(e); },
      interval: STATUS_INTERVAL_MS,
      shouldContinue: (data) => (data.jobs || []).some(jobIsActive),
    });
  }, []);
  useEffect(() => { load(); return () => stop.current?.(); }, [load]);
  return <JobTable jobs={jobs} loading={!jobs && !error} error={error} stale={stale} onRefresh={load} />;
}
