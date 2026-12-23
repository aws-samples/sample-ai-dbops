// 대상 DB 실시간 상태: Health Check 기본 임계로 AMP·CloudWatch 를 30초마다 다시 읽는다.
// 표의 행 ID 를 고정하고 이전 값을 유지한 채 갱신하므로 화면 전체가 다시 그려지지 않는다.
import { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import Popover from "@cloudscape-design/components/popover";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";
import Toggle from "@cloudscape-design/components/toggle";
import { api } from "../api.js";
import Sparkline from "../components/Sparkline.jsx";
import { ENGINE_LABEL, fmtTime, shortTarget } from "../format.js";
import { investigationStartResult } from "../start-result.js";
import { healthInvestigationSymptom, healthRuleText, isReaderLagNotApplicable } from "../health-model.js";
import { t, getLang } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const REFRESH_MS = 30000;
const STATUS = {
  ABNORMAL: ["error", "ABNORMAL"],
  OK: ["success", "OK"],
  UNKNOWN: ["warning", t("확인 불가")],
  SKIPPED: ["stopped", t("조사 때만")],
};
const ORDER = { ABNORMAL: 0, UNKNOWN: 1, OK: 2, SKIPPED: 3 };

// 단위별 표시 (ratio 는 % 로)
function fmt(v, unit) {
  if (v === null || v === undefined) return "-";
  if (unit === "ratio") return `${(v * 100).toFixed(1)}%`;
  const n = Math.abs(v) >= 100 ? v.toLocaleString("ko-KR", { maximumFractionDigits: 0 }) : `${+v.toFixed(2)}`;
  return unit && unit !== "%" ? `${n} ${unit}` : unit === "%" ? `${n}%` : n;
}

export default function TargetHealth({ targetId, notify, onStarted, openStartForm = false }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [auto, setAuto] = useState(true);
  const [busy, setBusy] = useState(false);
  const [starting, setStarting] = useState(false);
  const [asking, setAsking] = useState(false);
  const [symptom, setSymptom] = useState("");
  const alive = useRef(true);
  const request = useRef(null);

  const load = useCallback(async () => {
    if (request.current) return;
    const ac = new AbortController();
    request.current = ac;
    setBusy(true);
    try {
      const d = await api(`/api/targets/${targetId}/health`, { signal: ac.signal });
      if (!alive.current || request.current !== ac) return;
      setData(d);
      setError(null);
    } catch (e) {
      if (alive.current && request.current === ac) setError(e.message);
    } finally {
      if (request.current === ac) { request.current = null; if (alive.current) setBusy(false); }
    }
  }, [targetId]);

  useEffect(() => {
    alive.current = true;
    load();
    return () => { alive.current = false; request.current?.abort(); request.current = null; };
  }, [load]);
  useEffect(() => {
    if (!auto) return undefined;
    const t = setInterval(load, REFRESH_MS);
    return () => clearInterval(t);
  }, [auto, load]);

  const rows = [...(data?.checks || [])].sort((a, b) => ORDER[a.status] - ORDER[b.status]);
  const openStart = () => {
    setSymptom(healthInvestigationSymptom(rows, data?.observed_at));
    setAsking(true);
  };
  const [openedFor, setOpenedFor] = useState(null);
  useEffect(() => {
    if (!openStartForm) {
      setOpenedFor(null);
    } else if (data && !error && openedFor !== targetId) {
      openStart();
      setOpenedFor(targetId);
    }
  }, [openStartForm, !!data, !!error, targetId]);
  const start = async () => {
    if (starting || error) return;
    setStarting(true);
    try {
      const r = await api("/api/incidents", { method: "POST", body: JSON.stringify({ target_id: targetId, symptom, language: getLang() }) });
      const result = investigationStartResult(r);
      notify(result.type, result.message);
      onStarted?.();
      setAsking(false);
      location.hash = result.href;
    } catch (e) {
      notify("error", e.message);
    } finally {
      setStarting(false);
    }
  };

  return (
    <ContentLayout header={
      <Header variant="h1"
        description={[ENGINE_LABEL[data?.engine], data?.writer ? `writer ${data.writer}` : "", t("헬스 체크 정의의 기본 임계·최근 15분 최악값 기준 (서버 등급별 조사 기준과 다를 수 있음)")].filter(Boolean).join(" · ")}
        actions={
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Toggle checked={auto} onChange={({ detail }) => setAuto(detail.checked)}>{t("30초마다 갱신")}</Toggle>
            <Button iconName="refresh" loading={busy} onClick={load} ariaLabel={t("지금 갱신")} />
            <Button variant="primary" iconName="search" onClick={openStart} disabled={!data || !!error || starting}>{t("이 DB 조사 시작")}</Button>
          </SpaceBetween>
        }>
        {tx("{0} 실시간 상태", [shortTarget(targetId)])}
      </Header>
    }>
      <SpaceBetween size="l">
        <Link href="#/investigations">{t("← 조사 목록으로")}</Link>
        {error && <Alert type="error" header={t("실시간 상태를 불러오지 못했습니다")}
          action={<Button disabled={busy} onClick={load}>{t("다시 시도")}</Button>}>
          {data ? t("마지막으로 조회한 결과입니다. 현재 상태로 판단하지 마세요.") : t("조회 실패로 점검 결과를 표시할 수 없습니다. 점검 항목이 없거나 정상이라는 뜻이 아닙니다.")}
          <details><summary>{t("오류 상세")}</summary>{error === "'expr'" ? t("콘솔 서버가 CloudWatch 점검 정의를 처리하지 못했습니다. 수정된 서버를 다시 실행해야 합니다.") : error}</details>
        </Alert>}
        <Container>
          <ColumnLayout columns={4} variant="text-grid">
            {["ABNORMAL", "UNKNOWN", "OK", "SKIPPED"].map((k) => (
              <div key={k}>
                <Box variant="awsui-key-label"><StatusIndicator type={STATUS[k][0]}>{STATUS[k][1]}</StatusIndicator></Box>
                <Box variant="awsui-value-large">{data ? data.counts[k] : "-"}</Box>
              </div>
            ))}
          </ColumnLayout>
          <Box color="text-body-secondary" fontSize="body-s" margin={{ top: "s" }}>
            {tx("마지막 조회 {0} · 확인 불가는 값이 없다는 뜻이며 0 이나 정상으로 보지 않습니다", [fmtTime(data?.observed_at)])}
          </Box>
        </Container>
        <Table
          trackBy="id"
          loading={!data && !error}
          loadingText={t("AMP·CloudWatch 지표를 불러오는 중")}
          items={rows}
          variant="container"
          header={<Header variant="h2" counter={data ? `(${rows.length})` : ""}
            description={t("최근 30분 그래프의 가로선은 ABNORMAL 기준입니다")}>{t("헬스 체크 항목")}</Header>}
          columnDefinitions={[
            { id: "status", header: t("상태"), width: 150,
              cell: (r) => <StatusIndicator type={STATUS[r.status][0]}>{isReaderLagNotApplicable(r) ? t("해당 없음") : STATUS[r.status][1]}</StatusIndicator> },
            { id: "title", header: t("항목"), width: 260,
              cell: (r) => (
                <SpaceBetween size="xxxs">
                  <span>{r.title}</span>
                  <Box variant="code" fontSize="body-s" color="text-body-secondary">{r.id}</Box>
                </SpaceBetween>
              ) },
            { id: "value", header: t("현재값"), width: 130,
              cell: (r) => <Box fontWeight={r.status === "ABNORMAL" ? "bold" : "normal"}>{fmt(r.value, r.unit)}</Box> },
            { id: "rule", header: t("ABNORMAL 기준"), cell: healthRuleText },
            { id: "b1h", header: t("직전 1시간 평균"), width: 130, cell: (r) => (r.baseline_1h != null ? fmt(r.baseline_1h, r.unit) : "-") },
            { id: "spark", header: t("최근 30분"), width: 190,
              cell: (r) => (r.status === "SKIPPED" ? <Box color="text-body-secondary" fontSize="body-s">{r.note}</Box>
                : r.series_note ? <Box color="text-status-warning" fontSize="body-s">{r.series_note}</Box>
                : <Sparkline points={r.points} threshold={r.threshold} abnormal={r.status === "ABNORMAL"} />) },
            { id: "note", header: t("판정 근거"), width: 200,
              cell: (r) => (
                <SpaceBetween size="xxxs">
                  {r.status !== "SKIPPED" && <span>{r.note || "-"}</span>}
                  {r.query && (
                    <Popover size="large" header={typeof r.query === "string" ? "PromQL" : t("CloudWatch 조회 조건")} triggerType="text"
                      content={<Box variant="code" fontSize="body-s"><span className="md-pre" style={{ display: "block" }}>{typeof r.query === "string" ? r.query : JSON.stringify(r.query, null, 2)}</span></Box>}>
                      {t("쿼리 보기")}
                    </Popover>
                  )}
                </SpaceBetween>
              ) },
          ]}
          empty={<Box textAlign="center">{error ? t("조회 실패로 점검 결과를 표시할 수 없습니다") : t("점검 항목이 없습니다")}</Box>}
          wrapLines
        />
      </SpaceBetween>
      <Modal visible={asking} onDismiss={() => !starting && setAsking(false)} header={t("이 DB 조사 시작")}
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" disabled={starting} onClick={() => setAsking(false)}>{t("취소")}</Button>
          <Button variant="primary" loading={starting} disabled={!symptom.trim() || !!error} onClick={start}>{t("조사 시작")}</Button>
        </SpaceBetween></Box>}>
        <FormField label={t("증상")} description={t("대상 {0} · 조사 한 번에 토큰 약 40~50만", [targetId])}>
          <Textarea value={symptom} onChange={({ detail }) => setSymptom(detail.value)} rows={3} />
        </FormField>
      </Modal>
    </ContentLayout>
  );
}
