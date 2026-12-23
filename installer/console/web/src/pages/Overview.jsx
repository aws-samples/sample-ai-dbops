import React, { useEffect, useRef, useState } from "react";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Container from "@cloudscape-design/components/container";
import SpaceBetween from "@cloudscape-design/components/space-between";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Table from "@cloudscape-design/components/table";
import Button from "@cloudscape-design/components/button";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Link from "@cloudscape-design/components/link";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api, go } from "../api.js";
import { startPolling } from "../polling.js";
import StateBadge from "../components/StateBadge.jsx";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

// 콘솔 호스트(EC2)에서 실행 중이면 실행 주체 ARN의 세션 이름이 인스턴스 ID다 (…assumed-role/<역할>/i-0123…)
const hostId = (o) => (o?.identity?.arn || "").match(/\/(i-[0-9a-f]{8,17})$/)?.[1] || "";

export default function Overview({ notify, clearNotify }) {
  const [o, setO] = useState(null);
  const [loading, setLoading] = useState(false);
  const request = useRef(null);
  const key = "overview-connection";
  const load = () => {
    request.current?.();
    setLoading(true);
    request.current = startPolling({
      read: () => api("/api/overview"),
      onData: (data) => { setO(data); setLoading(false); },
      onRecovered: () => clearNotify(key),
      onTransientError: () => notify("warning", t("환경 정보를 다시 불러오는 중입니다. 현재 화면은 마지막으로 확인한 결과입니다."), { key }),
      onError: (error) => { notify("error", error.message, { key }); setLoading(false); },
      shouldContinue: () => false,
    });
  };
  useEffect(() => { load(); return () => { request.current?.(); clearNotify(key); }; }, [notify, clearNotify]);
  const missing = o ? o.required_tools.filter((t) => !o.tools[t]) : [];
  const deployed = o?.generated?.["amp-workspace-id"] || o?.generated?.["grafana-eks"] || o?.eks_owned;
  return (
    <ContentLayout header={
      <Header variant="h1" description={t("기존 AWS 데이터베이스에 엔진 수준 모니터링을 설치합니다. 기본 구성은 EKS 안의 Prometheus·Grafana를 사용합니다")}
        actions={<SpaceBetween direction="horizontal" size="xs">
          <Button iconName="refresh" loading={loading} onClick={load} />
          <Button onClick={() => go("/installations")}>{t("설치 현황")}</Button>
          <Button variant="primary" onClick={() => go("/wizard")}>{deployed ? t("설정 바꾸기") : t("설치 시작")}</Button>
        </SpaceBetween>}>{t("개요")}</Header>}>
      <SpaceBetween size="l">
        {missing.length > 0 && <Alert type="error" header={t("필수 도구가 없습니다")}>{tx("이 호스트에 {0}를 설치해야 배포할 수 있습니다 (console/host/ 템플릿으로 만든 호스트에는 이미 있음).", [missing.join(", ")])}</Alert>}
        {o?.identity_error && <Alert type="error" header={t("AWS 자격 증명")}>{o.identity_error}</Alert>}
        {o?.running_job && <Alert type="info" header={t("작업 실행 중")} action={<Button onClick={() => go(`/jobs/${o.running_job}`)}>{t("로그 보기")}</Button>}>{o.running_job}</Alert>}
        <Container header={<Header variant="h2">{t("환경")}</Header>}>
          <KeyValuePairs columns={4} items={[
            { label: t("계정"), value: o?.identity?.account || "-" },
            { label: t("리전"), value: o?.region || "-" },
            { label: t("실행 주체"), value: <Box variant="small">{o?.identity?.arn || "-"}</Box> },
            { label: "IAM Identity Center", value: o ? <StatusIndicator type={o.identity_center || o.backend !== "managed" ? "info" : "warning"}>{o.identity_center ? t("구성됨 · 사용자 로그인 별도 확인") : o.backend === "managed" ? t("없음 — 관리형 배포 전에 구성 필요") : t("없음 (EKS 백엔드는 필요 없음)")}</StatusIndicator> : "-" },
          ]} />
        </Container>
        <ColumnLayout columns={2}>
          <Container header={<Header variant="h2" description={t("이 설치가 만든 리소스")}>{t("배포 상태")}</Header>}>
            <KeyValuePairs columns={2} items={[
              { label: t("프로젝트"), value: o?.project || "-" },
              { label: t("설정"), value: o ? <StatusIndicator type={o.draft_ready ? "success" : "pending"}>{o.draft_ready ? t("완료") : t("마법사에서 채우기")}</StatusIndicator> : "-" },
              { label: `EKS ${o?.eks?.name || ""}`, value: <StateBadge state={o?.eks?.status} /> },
              { label: t("지표 백엔드"), value: o?.backend === "managed" ? t("AWS 관리형 (AMP + AMG)") : t("EKS 안 (Prometheus + Grafana)") },
              ...(o?.backend === "managed" ? [
                { label: t("AMP 워크스페이스"), value: o?.generated?.["amp-workspace-id"] || "-" },
                { label: t("AMG 워크스페이스"), value: o?.generated?.["amg-workspace-id"] || "-" },
              ] : [
                { label: "Grafana", value: o?.generated?.["grafana-eks"] ? t("배포됨 (EKS 내부 서비스)") : "-" },
                ...(o?.generated?.["amp-mirror"] ? [
                  { label: t("AI용 AMP 지표 미러"), value: <Box variant="small"><Box variant="code">{o.generated["amp-mirror"]}</Box> {t("— AI 스택 배포 화면의 AMP 워크스페이스로 고르세요")}</Box> },
                ] : []),
              ]),
              { label: t("알림 SNS"), value: o?.generated?.["sns-topic-arn"] ? t("있음") : "-" },
            ]} />
            {/* Grafana는 EKS 안에만 있다. 여는 방법은 PC에서 실행하는 스크립트(저장소 installer/console/host)이고, 호스트 ID를 채워서 보여 준다 */}
            {o?.backend !== "managed" && o?.generated?.["grafana-eks"] && <Box variant="small" margin={{ top: "m" }}>
              {t("Grafana 열기 — AWS CLI와 Session Manager 플러그인이 있는 PC에서 실행합니다:")}{" "}
              <Box variant="code">open-grafana.sh {hostId(o) || t("<호스트 인스턴스 ID>")} {o?.region || ""} 3000 --password</Box>
            </Box>}
          </Container>
          <Container header={<Header variant="h2">{t("이 호스트의 도구")}</Header>}>
            <ColumnLayout columns={3} variant="text-grid">
              {o && Object.entries(o.tools).map(([tool, ok]) => (
                <StatusIndicator key={tool} type={ok ? "success" : o.required_tools.includes(tool) ? "error" : "stopped"}>
                  {tool}{!ok && !o.required_tools.includes(tool) ? t(" (선택)") : ""}
                </StatusIndicator>
              ))}
            </ColumnLayout>
          </Container>
        </ColumnLayout>
        <Table
          header={<Header variant="h2" counter={o ? `(${o.pods.length})` : ""} description="namespace db-monitoring">{t("수집기 Pod")}</Header>}
          items={o?.pods || []}
          loading={!o}
          empty={<Box textAlign="center" color="inherit">{o?.pods_error || t("아직 배포된 수집기가 없습니다")} <Link onFollow={() => go("/wizard")}>{t("설치 마법사")}</Link></Box>}
          columnDefinitions={[
            { id: "name", header: "Pod", cell: (p) => p.name },
            { id: "db", header: t("대상"), cell: (p) => p.db || "-" },
            { id: "phase", header: t("상태"), cell: (p) => <StatusIndicator type={p.ready || p.phase === "Succeeded" ? "success" : p.phase === "Failed" ? "error" : "pending"}>{p.phase}{p.ready || p.phase === "Succeeded" || p.phase === "Failed" ? "" : t(" (준비 중)")}</StatusIndicator> },
          ]}
        />
      </SpaceBetween>
    </ContentLayout>
  );
}
