// 대상 DB 실시간 상태: Health Check 항목(조사와 같은 식·같은 판정)을 30초마다 AMP 에서 다시 읽는다.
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
import Modal from "@cloudscape-design/components/modal";
import Popover from "@cloudscape-design/components/popover";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";
import Toggle from "@cloudscape-design/components/toggle";
import { api } from "../api.js";
import Sparkline from "../components/Sparkline.jsx";
import { ENGINE_LABEL, shortTarget } from "../format.js";
import { t, getLang } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const REFRESH_MS = 30000;
const LAB_ENGINES = { "integrated-db-monitoring-postgresql-cluster": "postgresql", "integrated-db-monitoring-mysql-cluster": "mysql" };
const STATUS = {
  ABNORMAL: ["error", "ABNORMAL"],
  OK: ["success", "OK"],
  UNKNOWN: ["warning", t("확인 불가")],
  SKIPPED: ["stopped", t("조사 때만")],
};
const ORDER = { ABNORMAL: 0, UNKNOWN: 1, OK: 2, SKIPPED: 3 };
const mmss = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;

// 단위별 표시 (ratio 는 % 로)
function fmt(v, unit) {
  if (v === null || v === undefined) return "-";
  if (unit === "ratio") return `${(v * 100).toFixed(1)}%`;
  const n = Math.abs(v) >= 100 ? v.toLocaleString("ko-KR", { maximumFractionDigits: 0 }) : `${+v.toFixed(2)}`;
  return unit && unit !== "%" ? `${n} ${unit}` : unit === "%" ? `${n}%` : n;
}

export default function TargetHealth({ targetId, notify, config, onStarted }) {
  const [data, setData] = useState(null);
  const [lab, setLab] = useState(null);
  const [error, setError] = useState(null);
  const [auto, setAuto] = useState(true);
  const [busy, setBusy] = useState(false);
  const [asking, setAsking] = useState(false);
  const [symptom, setSymptom] = useState("");
  const alive = useRef(true);
  const labEngine = config?.lab_enabled ? LAB_ENGINES[targetId] : null;

  const load = useCallback(async () => {
    setBusy(true);
    try {
      const [d, l] = await Promise.all([
        api(`/api/targets/${targetId}/health`),
        labEngine ? api("/api/lab/status").catch(() => null) : Promise.resolve(null),
      ]);
      if (!alive.current) return;
      setData(d);
      setLab(l?.engines?.[labEngine]?.lab || null);
      setError(null);
    } catch (e) {
      if (alive.current) setError(e.message);
    } finally {
      if (alive.current) setBusy(false);
    }
  }, [targetId, labEngine]);

  useEffect(() => {
    alive.current = true;
    load();
    return () => { alive.current = false; };
  }, [load]);
  useEffect(() => {
    if (!auto) return undefined;
    const t = setInterval(load, REFRESH_MS);
    return () => clearInterval(t);
  }, [auto, load]);

  const rows = [...(data?.checks || [])].sort((a, b) => ORDER[a.status] - ORDER[b.status]);
  const abnormal = rows.filter((r) => r.status === "ABNORMAL");

  const openStart = () => {
    setSymptom(abnormal.length
      ? t("실시간 상태에서 이상 항목이 보입니다: {0}. 원인을 찾아줘", [abnormal.map((r) => `${r.title} ${fmt(r.value, r.unit)}`).join(", ")])
      : t("상태를 점검해줘"));
    setAsking(true);
  };
  const start = async () => {
    setBusy(true);
    try {
      // 주입 중이면 랩 경로로 시작해 주입 정보를 Journal 에 남긴다 (에이전트 입력에는 들어가지 않음)
      const r = lab
        ? await api("/api/lab/investigate", { method: "POST", body: JSON.stringify({ engine: labEngine, symptom }) })
        : await api("/api/incidents", { method: "POST", body: JSON.stringify({ target_id: targetId, symptom, language: getLang() }) });
      notify("success", t("조사를 시작했습니다"));
      onStarted?.();
      if (r.incident_id) location.hash = `#/incident/${r.incident_id}`;
    } catch (e) {
      notify("error", e.message);
    } finally {
      setBusy(false);
      setAsking(false);
    }
  };

  return (
    <ContentLayout header={
      <Header variant="h1"
        description={t("{0}{1} · 조사의 헬스 체크와 같은 식·같은 기준", [ENGINE_LABEL[data?.engine] || "", data?.writer ? ` · writer ${data.writer}` : ""])}
        actions={
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Toggle checked={auto} onChange={({ detail }) => setAuto(detail.checked)}>{t("30초마다 갱신")}</Toggle>
            <Button iconName="refresh" loading={busy} onClick={load} ariaLabel={t("지금 갱신")} />
            <Button variant="primary" iconName="search" onClick={openStart} disabled={!data}>{t("이 DB 조사 시작")}</Button>
          </SpaceBetween>
        }>
        {tx("{0} 실시간 상태", [shortTarget(targetId)])}
      </Header>
    }>
      <SpaceBetween size="l">
        {error && <Alert type="error" header={t("불러오지 못했습니다")}>{error}</Alert>}
        {lab && (
          <Alert type="warning" header={t("장애 주입 중 · {0}{1} · 남은 시간 {2}", [labEngine === "postgresql" ? "PG" : "MY", lab.case, mmss(lab.remaining_s)])}
            action={<Button href="#/lab">{t("장애 주입 랩")}</Button>}>
            {t("기준을 넘는 항목이 생기면 \"이 DB 조사 시작\"을 누르세요. 지표는 1분 간격으로 수집되므로 주입 후 2~3분 뒤에 나타납니다.")}
          </Alert>
        )}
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
            {tx("마지막 조회 {0} · 확인 불가는 값이 없다는 뜻이며 0 이나 정상으로 보지 않습니다", [data ? new Date(data.observed_at).toLocaleTimeString("ko-KR", { hour12: false }) : "-"])}
          </Box>
        </Container>
        <Table
          trackBy="id"
          loading={!data && !error}
          loadingText={t("AMP 에서 불러오는 중")}
          items={rows}
          variant="container"
          header={<Header variant="h2" counter={data ? `(${rows.length})` : ""}
            description={t("최근 30분 그래프의 가로선은 ABNORMAL 기준입니다")}>{t("헬스 체크 항목")}</Header>}
          columnDefinitions={[
            { id: "status", header: t("상태"), width: 150,
              cell: (r) => <StatusIndicator type={STATUS[r.status][0]}>{STATUS[r.status][1]}</StatusIndicator> },
            { id: "title", header: t("항목"), width: 260,
              cell: (r) => (
                <SpaceBetween size="xxxs">
                  <span>{r.title}</span>
                  <Box variant="code" fontSize="body-s" color="text-body-secondary">{r.id}</Box>
                </SpaceBetween>
              ) },
            { id: "value", header: t("현재값"), width: 130,
              cell: (r) => <Box fontWeight={r.status === "ABNORMAL" ? "bold" : "normal"}>{fmt(r.value, r.unit)}</Box> },
            { id: "rule", header: t("ABNORMAL 기준"), cell: (r) => r.rule },
            { id: "b1h", header: t("직전 1시간 평균"), width: 130, cell: (r) => (r.baseline_1h != null ? fmt(r.baseline_1h, r.unit) : "-") },
            { id: "spark", header: t("최근 30분"), width: 190,
              cell: (r) => (r.status === "SKIPPED" ? <Box color="text-body-secondary" fontSize="body-s">{r.note}</Box>
                : <Sparkline points={r.points} threshold={r.threshold} abnormal={r.status === "ABNORMAL"} />) },
            { id: "note", header: t("판정 근거"), width: 200,
              cell: (r) => (
                <SpaceBetween size="xxxs">
                  {r.status !== "SKIPPED" && <span>{r.note || "-"}</span>}
                  {r.query && (
                    <Popover size="large" header="PromQL" triggerType="text"
                      content={<Box variant="code" fontSize="body-s"><span className="md-pre" style={{ display: "block" }}>{r.query}</span></Box>}>
                      {t("쿼리 보기")}
                    </Popover>
                  )}
                </SpaceBetween>
              ) },
          ]}
          empty={<Box textAlign="center">{t("점검 항목이 없습니다")}</Box>}
          wrapLines
        />
      </SpaceBetween>
      <Modal visible={asking} onDismiss={() => setAsking(false)} header={t("이 DB 조사 시작")}
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={() => setAsking(false)}>{t("취소")}</Button>
          <Button variant="primary" loading={busy} disabled={!symptom.trim()} onClick={start}>{t("조사 시작")}</Button>
        </SpaceBetween></Box>}>
        <FormField label={t("증상")} description={t("대상 {0} · 조사 한 번에 토큰 약 40~50만", [targetId])}>
          <Textarea value={symptom} onChange={({ detail }) => setSymptom(detail.value)} rows={3} />
        </FormField>
      </Modal>
    </ContentLayout>
  );
}
