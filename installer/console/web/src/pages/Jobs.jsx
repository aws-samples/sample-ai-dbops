import React, { useEffect, useRef, useState } from "react";
import Table from "@cloudscape-design/components/table";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Button from "@cloudscape-design/components/button";
import { api, go } from "../api.js";
import { startPolling } from "../polling.js";
import StateBadge from "../components/StateBadge.jsx";
import { formatLocalTime } from "../time.js";
import { t } from "../i18n.js";

const NOWRAP = { whiteSpace: "nowrap" };

export default function Jobs({ notify, clearNotify }) {
  const [jobs, setJobs] = useState(null);
  const request = useRef(null);
  const key = "jobs-connection";
  const load = () => {
    request.current?.();
    request.current = startPolling({
      read: () => api("/api/jobs"),
      onData: (data) => setJobs(data.jobs),
      onRecovered: () => clearNotify(key),
      onTransientError: () => notify("warning", t("작업 기록을 다시 불러오는 중입니다. 현재 목록은 마지막으로 확인한 결과입니다."), { key }),
      onError: (error) => notify("error", error.message, { key }),
      interval: 5000,
    });
  };
  useEffect(() => { load(); return () => { request.current?.(); clearNotify(key); }; }, [notify, clearNotify]);
  return (
    <Table
      variant="full-page"
      header={<Header variant="h1" counter={jobs ? `(${jobs.length})` : ""} actions={<Button iconName="refresh" onClick={load} />}>{t("작업 기록")}</Header>}
      loading={!jobs}
      items={jobs || []}
      empty={t("아직 실행한 작업이 없습니다")}
      wrapLines
      columnDefinitions={[
        // 긴 단계 문구는 줄바꿈하고 시각은 한 줄로 둔다. 줄바꿈이 없으면 표가 본문보다 넓어져 "종료" 열이 화면 밖으로 밀렸다
        { id: "title", header: t("작업"), minWidth: 200, cell: (j) => <Link onFollow={() => go(`/jobs/${j.id}`)}>{j.title}</Link> },
        { id: "status", header: t("상태"), minWidth: 100, cell: (j) => <span style={NOWRAP}><StateBadge state={j.status} /></span> },
        { id: "step", header: t("마지막 단계"), minWidth: 180, cell: (j) => j.status === "succeeded" ? t("완료") : j.step || "-" },
        { id: "started", header: t("시작"), minWidth: 215, cell: (j) => <span style={NOWRAP}>{formatLocalTime(j.started)}</span> },
        { id: "ended", header: t("종료"), minWidth: 215, cell: (j) => <span style={NOWRAP}>{formatLocalTime(j.ended)}</span> },
      ]}
    />
  );
}
