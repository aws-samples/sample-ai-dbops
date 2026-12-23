import React, { useEffect, useRef, useState } from "react";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Container from "@cloudscape-design/components/container";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import Button from "@cloudscape-design/components/button";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Link from "@cloudscape-design/components/link";
import Input from "@cloudscape-design/components/input";
import Tabs from "@cloudscape-design/components/tabs";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api, go } from "../api.js";
import { hiddenInUnified } from "../install-state.js";
import { startPolling } from "../polling.js";
import StateBadge from "../components/StateBadge.jsx";
import { formatLocalTime } from "../time.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const STATES = {
  ready: ["success", t("정상")], on: ["success", t("설치됨")], verified: ["success", t("확인 완료")],
  pending: ["in-progress", t("진행 중")], waiting: ["pending", t("확인 대기")],
  degraded: ["error", t("문제 있음")], missing: ["stopped", t("없음")], unknown: ["warning", t("조회 불가")],
  stopped: ["stopped", t("중지됨")], off: ["stopped", t("미설치")], configured: ["pending", t("적용 필요")],
};
const scoped = (page, cluster) => `${page}?cluster=${encodeURIComponent(cluster)}`;
function CurrentState({ row }) {
  const [type, label] = STATES[row.state] || STATES.unknown;
  return <SpaceBetween size="xxs"><StatusIndicator type={type}>{label}</StatusIndicator>
    <Box variant="small" color="text-body-secondary">{row.status || row.detail}</Box></SpaceBetween>;
}
function JobLink({ job }) {
  return job ? <SpaceBetween size="xxs">
    <Link onFollow={() => go(`/jobs/${job.id}`)}>{job.title}</Link><StateBadge state={job.status} />
    <Box variant="small">{formatLocalTime(job.ended || job.started)}</Box>
  </SpaceBetween> : <Box color="text-body-secondary">{t("작업 기록 없음")}</Box>;
}
export default function Installations({ notify, clearNotify, selectedCluster, unified }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const request = useRef(null);
  const key = "installations-connection";
  const load = () => {
    request.current?.(); setLoading(true); setError("");
    request.current = startPolling({
      read: () => api(selectedCluster ? `/api/installations/installation/${encodeURIComponent(selectedCluster)}` : "/api/installations"),
      onData: (value) => { setData(value); setLoading(false); }, onRecovered: () => clearNotify(key),
      onTransientError: () => notify("warning", t("설치 상태에 다시 연결하는 중입니다. 현재 표시는 마지막 조회 결과입니다."), { key }),
      onError: (e) => { setError(e.message); setLoading(false); clearNotify(key); }, shouldContinue: () => false,
    });
  };
  useEffect(() => { load(); return () => { request.current?.(); clearNotify(key); }; }, [selectedCluster, notify, clearNotify]);
  const rows = (data?.installations || []).filter((r) => `${r.name} ${r.cluster}`.toLowerCase().includes(query.toLowerCase()));
  const installed = data?.addons?.filter((a) => a.installed) || [];
  return <ContentLayout header={<Header variant="h1" actions={<SpaceBetween direction="horizontal" size="xs">
    {selectedCluster && <Button onClick={() => go("/installations")}>{t("설치 목록")}</Button>}
    <Button iconName="refresh" loading={loading} onClick={load}>{t("새로고침")}</Button></SpaceBetween>}
    description={selectedCluster ? t("이 설치의 기본 구성과 애드온을 같은 EKS 기준으로 확인합니다.") : t("배포한 설치를 선택하면 해당 EKS의 기본 구성과 설치된 애드온을 확인할 수 있습니다.")}>
    {selectedCluster ? t("{0} · 설치 상세", [data?.name || selectedCluster]) : t("설치 현황")}</Header>}>
    <SpaceBetween size="l">
      {error && <Alert type="error">{error}</Alert>}
      {data?.errors?.length > 0 && <Alert type="warning">{data.errors.join(" ")}</Alert>}
      {!selectedCluster && <Table header={<Header variant="h2" counter={`(${rows.length})`}>{t("최근 배포한 설치")}</Header>}
        loading={loading && !data} items={rows} trackBy="id" wrapLines
        filter={<Input ariaLabel={t("설치 검색")} type="search" placeholder={t("설치 이름 또는 EKS 검색")} value={query} onChange={({ detail }) => setQuery(detail.value)} />}
        empty={error || t("이 콘솔에서 배포한 설치가 없습니다. 기본 배포를 먼저 진행하세요.")}
        columnDefinitions={[
          // 짧은 열에 최소 너비를 준다. "설치된 애드온"이 길어지면 이름·버튼이 두 줄로 꺾였다
          { id: "name", header: t("설치 이름"), minWidth: 120, cell: (r) => <Link onFollow={() => go(`/installations/${encodeURIComponent(r.cluster)}`)}>{r.name}</Link> },
          { id: "cluster", header: t("EKS 클러스터"), minWidth: 130, cell: (r) => r.cluster },
          { id: "state", header: t("현재 상태"), minWidth: 150, cell: (r) => <CurrentState row={r} /> },
          { id: "addons", header: t("설치된 애드온"), minWidth: 200, cell: (r) => {
            const items = r.addons.filter((a) => a.installed);
            return <SpaceBetween size="xxs"><Box>{tx("{0}개", [items.length])}</Box><Box variant="small">{items.map((a) => a.name).join(" · ") || t("없음")}</Box></SpaceBetween>;
          } },
          { id: "job", header: t("최근 배포"), minWidth: 150, cell: (r) => <JobLink job={r.last_job} /> },
          { id: "action", header: t("확인"), minWidth: 110, cell: (r) => <Button wrapText={false} onClick={() => go(`/installations/${encodeURIComponent(r.cluster)}`)}>{t("상세 보기")}</Button> },
        ]} />}
      {selectedCluster && data && <>
        <Container><KeyValuePairs columns={3} items={[
          { label: t("설치 이름"), value: data.name }, { label: t("EKS 클러스터"), value: data.cluster },
          { label: t("현재 상태"), value: <CurrentState row={data} /> },
          { label: t("계정 / 리전"), value: `${data.account} / ${data.region}` },
          { label: t("설치된 애드온"), value: t("{0}개", [installed.length]) }, { label: t("마지막 조회"), value: formatLocalTime(data.checked_at) },
        ]} /></Container>
        {data.issues?.length > 0 && <Alert type="warning">{data.issues.join(" ")}</Alert>}
        <SpaceBetween direction="horizontal" size="s">
          <Button variant="primary" onClick={() => go(scoped("/addons", data.cluster))}>{t("이 설치의 애드온 관리")}</Button>
          <Button onClick={() => go(scoped("/apps", data.cluster))}>{t("이 EKS의 앱 등록")}</Button>
          <Button href={data.console_url} target="_blank" iconName="external">{t("EKS 콘솔")}</Button>
        </SpaceBetween>
        <Tabs tabs={[
          { id: "addons", label: t("애드온 ({0}개 설치됨)", [installed.length]), content: <SpaceBetween size="l">
            <Table header={<Header variant="h2" description={t("{0}에 적용된 확장 기능입니다. 미설치 기능도 구분해서 표시합니다.", [data.cluster])}>{t("이 설치의 애드온")}</Header>}
              items={(data.addons || []).filter((a) => !hiddenInUnified(unified, a.id, a.installed))} trackBy="id" wrapLines columnDefinitions={[
                { id: "name", header: t("애드온"), minWidth: 190, cell: (a) => a.name },
                { id: "installed", header: t("설치 여부"), minWidth: 130, cell: (a) => a.installed == null ? t("확인 불가") : a.installed ? t("설치됨") : t("미설치 / 미적용") },
                { id: "state", header: t("현재 상태"), minWidth: 260, cell: (a) => <CurrentState row={a} /> },
                { id: "version", header: t("버전"), minWidth: 90, cell: (a) => a.version || "-" },
                { id: "job", header: t("최근 작업 및 로그"), minWidth: 170, cell: (a) => <JobLink job={a.last_job} /> },
              ]} />
            {data.eks_addons_error && <Alert type="warning">{data.eks_addons_error}</Alert>}
            <Table header={<Header variant="h2" description={t("CloudWatch Observability와 EKS의 네트워크·DNS·스토리지 애드온입니다.")}>{t("EKS에 등록된 애드온")}</Header>}
              items={data.eks_addons || []} empty={data.eks_addons_error ? t("조회할 수 없습니다.") : t("등록된 EKS 애드온이 없습니다.")}
              columnDefinitions={[{ id: "name", header: t("이름"), cell: (a) => a.name },
                { id: "version", header: t("버전"), cell: (a) => a.version }, { id: "state", header: t("상태"), cell: (a) => <CurrentState row={a} /> }]} />
          </SpaceBetween> },
          { id: "base", label: t("기본 구성"), content: <SpaceBetween size="l">
            <Table header={<Header variant="h2">{t("기본 리소스")}</Header>} items={data.components || []}
              columnDefinitions={[{ id: "name", header: t("이름"), cell: (r) => r.name }, { id: "kind", header: t("구성"), cell: (r) => r.kind },
                { id: "state", header: t("상태"), cell: (r) => <CurrentState row={r} /> }]} />
            <Table header={<Header variant="h2">{t("대상 DB")}</Header>} items={data.databases || []} empty={t("저장된 DB 대상이 없습니다.")}
              columnDefinitions={[{ id: "name", header: t("이름"), cell: (d) => d.name }, { id: "engine", header: t("엔진"), cell: (d) => d.engine },
                { id: "endpoint", header: t("엔드포인트"), cell: (d) => d.endpoint }]} />
            <Table header={<Header variant="h2">{t("모니터링 Pod")}</Header>} items={data.pods || []} empty={t("상시 실행 Pod가 없습니다.")}
              columnDefinitions={[{ id: "name", header: t("이름"), cell: (p) => p.name }, { id: "phase", header: t("상태"), cell: (p) => p.phase },
                { id: "ready", header: t("준비"), cell: (p) => p.ready ? "Ready" : t("준비 안 됨") }]} />
          </SpaceBetween> },
          { id: "apps", label: t("앱 및 서비스"), content: <SpaceBetween size="l">
            <Button onClick={() => go(scoped("/apps", data.cluster))}>{t("이 EKS의 앱 등록 화면 열기")}</Button>
            {data.workloads_error && <Alert type="warning">{data.workloads_error}</Alert>}
            <Table header={<Header variant="h2">{t("계측한 앱")}</Header>} items={data.workloads || []}
              empty={data.workloads_error ? t("앱을 조회할 수 없습니다.") : t("이 EKS에 계측한 앱이 없습니다.")}
              columnDefinitions={[{ id: "name", header: t("앱"), cell: (w) => `${w.namespace}/${w.name}` },
                { id: "lang", header: t("언어"), cell: (w) => w.languages.join(", ") }, { id: "ready", header: t("준비"), cell: (w) => `${w.ready}/${w.desired}` }]} />
            {data.services_error && <Alert type="warning">{data.services_error}</Alert>}
            <Table header={<Header variant="h2" description={t("최근 3시간 동안 이 EKS에서 보고된 서비스입니다.")}>{t("보고된 서비스")}</Header>}
              items={data.services || []} empty={data.services_error ? t("조회할 수 없습니다.") : t("최근 보고된 서비스가 없습니다.")}
              columnDefinitions={[{ id: "name", header: t("이름"), cell: (s) => s.name }, { id: "env", header: t("환경"), cell: (s) => s.environment }]} />
          </SpaceBetween> },
          { id: "jobs", label: t("작업 기록"), content: <Table header={<Header variant="h2">{t("이 설치의 작업 기록")}</Header>} items={data.jobs || []}
            columnDefinitions={[{ id: "job", header: t("작업"), cell: (j) => <JobLink job={j} /> },
              { id: "result", header: t("결과"), cell: (j) => j.result?.summary || j.step || "-" }]} /> },
        ]} />
      </>}
    </SpaceBetween>
  </ContentLayout>;
}
