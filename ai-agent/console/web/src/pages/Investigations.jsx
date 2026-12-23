import { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Link from "@cloudscape-design/components/link";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { api } from "../api.js";
import { ENGINE_LABEL, fmtTime, shortTarget, statusOf } from "../format.js";
import { filterInvestigations, investigationTitle, sortInvestigations } from "../history-model.js";
import { appWording, targetColumnLabels, targetHref } from "../appsignals-model.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const ALL_STATUS = { value: "", label: t("모든 상태") };
const ALL_TARGET = { value: "", label: t("모든 대상 DB") };
const PAGE_SIZE = 10;

export default function Investigations() {
  const [items, setItems] = useState([]);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [updated, setUpdated] = useState(null);
  const [revision, setRevision] = useState(0);
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState(ALL_STATUS);
  const [target, setTarget] = useState(ALL_TARGET);
  const [page, setPage] = useState(1);
  const [sort, setSort] = useState({ sortingField: "started_at" });
  const [descending, setDescending] = useState(true);

  // 목록 화면에서만 읽기 폴링. 이전 요청 종료 후 예약하며, 수동 갱신/페이지 이탈 시 취소한다.
  useEffect(() => {
    const ac = new AbortController();
    let stopped = false, timer;
    const load = async () => {
      setBusy(true);
      try {
        const data = await api("/api/incidents", { signal: ac.signal });
        if (stopped) return;
        if (!Array.isArray(data)) throw new Error(t("조사 목록 응답 형식이 올바르지 않습니다"));
        setItems(data); setLoaded(true); setError(""); setUpdated(new Date().toISOString());
      } catch (e) {
        if (!stopped) setError(e.message);
      } finally {
        if (!stopped) { setBusy(false); timer = setTimeout(load, 10000); }
      }
    };
    load();
    return () => { stopped = true; clearTimeout(timer); ac.abort(); };
  }, [revision]);

  const statuses = [ALL_STATUS, ...[...new Set(items.map((i) => i.status).filter(Boolean))]
    .sort().map((value) => ({ value, label: statusOf(value).label }))];
  // 애플리케이션 조사가 목록에 있을 때만 "대상 DB" 를 "대상" 으로 적는다 (DB 조사만 있으면 기존 문구 그대로)
  const labels = targetColumnLabels(items);
  const allTargets = { ...ALL_TARGET, label: labels.all };
  const targets = [allTargets, ...[...new Set(items.map((i) => i.target_id).filter(Boolean))]
    .sort().map((value) => ({ value, label: shortTarget(value) }))];
  const filtered = sortInvestigations(filterInvestigations(items, { query, status: status.value, target: target.value }), sort.sortingField, descending);
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount);
  const resetFilters = () => { setQuery(""); setStatus(ALL_STATUS); setTarget(ALL_TARGET); setPage(1); };
  // 열 최소 너비의 합이 본문(1320px 화면에서 약 990px)을 넘지 않게 둔다. 넘으면 마지막 열이 화면 밖으로 밀려 표를 옆으로 밀어야 보였다.
  const columns = [
    { id: "investigation", header: t("조사"), minWidth: 250, cell: (i) => <div className="investigation-title">
      <Link href={`#/incident/${i.incident_id}`}>{investigationTitle(i)}</Link>
      <div className="investigation-id">{i.incident_id}</div>
    </div> },
    { id: "target", header: labels.column, sortingField: "target_id", minWidth: 165, cell: (i) => <div className="investigation-target">
      {/* 애플리케이션 대상(svc-…)은 서비스 화면으로, DB 대상은 기존대로 대상 DB 화면으로 */}
      <Link href={targetHref(i)}>{shortTarget(i.target_id) || t("미기록")}</Link>
      <div className="muted">{ENGINE_LABEL[i.engine] || i.engine || "-"}</div>
    </div> },
    { id: "status", header: t("상태"), sortingField: "status", minWidth: 125, cell: (i) => {
      const s = statusOf(i.status);
      return <StatusIndicator type={s.type}>{appWording(i, `status:${i.status}`, s.label)}</StatusIndicator>;
    } },
    { id: "started_at", header: t("조사 시작 (KST)"), sortingField: "started_at", minWidth: 170,
      cell: (i) => <time className="investigation-date" dateTime={i.started_at}>{fmtTime(i.started_at, { showZone: false })}</time> },
    { id: "finished_at", header: t("처리 종료 (KST)"), sortingField: "finished_at", minWidth: 170,
      cell: (i) => i.finished_at ? <time className="investigation-date" dateTime={i.finished_at}>{fmtTime(i.finished_at, { showZone: false })}</time> : <Box color="text-body-secondary">—</Box> },
  ];

  return <ContentLayout header={<Header variant="h1" description={labels.description}
    actions={<Button variant="primary" iconName="add-plus" href="#/new">{t("새 조사 시작")}</Button>}>{t("DB 인스턴스 조사")}</Header>}>
    <SpaceBetween size="m">
      {error && <Alert type="error" header={t("조사 목록을 갱신하지 못했습니다")}
        action={<Button onClick={() => setRevision((r) => r + 1)} disabled={busy}>{t("다시 시도")}</Button>}>
        {error}{loaded && t(" · 마지막으로 불러온 목록을 표시하고 있습니다.")}
      </Alert>}
      <Table items={filtered.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE)}
        trackBy="incident_id" columnDefinitions={columns} wrapLines
        loading={!loaded && busy} loadingText={t("조사 목록을 불러오는 중")}
        header={<Header variant="h2" counter={loaded ? `(${filtered.length})` : ""}
          description={t("최근 최대 50건 · 목록은 10초 간격 자동 갱신 · 한국 표준시 KST (UTC+9)")}
          actions={<Button iconName="refresh" ariaLabel={t("조사 목록 새로고침")} disabled={busy} onClick={() => setRevision((r) => r + 1)}>{t("새로고침")}</Button>}>{t("조사 목록")}</Header>}
        filter={<div className="investigation-filters">
          <Input type="search" ariaLabel={t("조사 검색")} placeholder={t("증상, 조사 ID, DB 이름으로 검색")}
            value={query} onChange={({ detail }) => { setQuery(detail.value); setPage(1); }} />
          <Select ariaLabel={t("조사 상태 필터")} options={statuses} selectedOption={status}
            onChange={({ detail }) => { setStatus(detail.selectedOption); setPage(1); }} />
          <Select ariaLabel={t("{0} 필터", [labels.column])} options={targets} selectedOption={target.value ? target : allTargets}
            onChange={({ detail }) => { setTarget(detail.selectedOption); setPage(1); }} />
        </div>}
        sortingColumn={sort} sortingDescending={descending}
        onSortingChange={({ detail }) => { setSort(detail.sortingColumn); setDescending(detail.isDescending); setPage(1); }}
        pagination={<Pagination currentPageIndex={currentPage} pagesCount={pageCount}
          onChange={({ detail }) => setPage(detail.currentPageIndex)}
          ariaLabels={{ nextPageLabel: t("다음 조사 목록"), previousPageLabel: t("이전 조사 목록"), pageLabel: (n) => t("{0}페이지", [n]) }} />}
        empty={<Box textAlign="center" padding="l"><SpaceBetween size="s">
          <b>{error && !loaded ? t("조사 목록을 불러올 수 없습니다") : items.length ? t("조건에 맞는 조사가 없습니다") : t("아직 시작된 조사가 없습니다")}</b>
          {items.length > 0 ? <Button onClick={resetFilters}>{t("필터 초기화")}</Button>
            : !error && <Button href="#/new">{t("새 조사 시작")}</Button>}
        </SpaceBetween></Box>} />
      <p className="muted investigation-updated" role="status">{tx("마지막 목록 갱신 {0} · 처리 종료는 조사·승인·실행을 포함한 전체 처리의 종료 시각입니다.", [fmtTime(updated)])}</p>
    </SpaceBetween>
  </ContentLayout>;
}
