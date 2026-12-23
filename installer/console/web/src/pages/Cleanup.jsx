import React, { useEffect, useState } from "react";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Container from "@cloudscape-design/components/container";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import { api, go } from "../api.js";
import ConfirmModal from "../components/ConfirmModal.jsx";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

export default function Cleanup({ notify, session, unified }) {
  const [keep, setKeep] = useState(true);
  const [open, setOpen] = useState(false);
  const [backend, setBackend] = useState(null);
  const [owned, setOwned] = useState(null);
  const [project, setProject] = useState(session?.project);
  const [delEks, setDelEks] = useState(true);
  useEffect(() => {
    api("/api/draft").then((r) => { setBackend(r.draft.backend?.type || "eks"); setProject(r.draft.project_name); }).catch((e) => notify("error", e.message));
    api("/api/overview").then((o) => setOwned(!!o.eks_owned)).catch((e) => notify("error", e.message));
  }, []);
  const run = (dry, confirm) => api("/api/cleanup", { body: { dry_run: dry, keep_data: backend === "managed" && keep, confirm, delete_eks: delEks } })
    .then((j) => go(`/jobs/${j.id}`)).catch((e) => notify("error", e.message));
  return (
    <ContentLayout header={<Header variant="h1" description={t("이 플랫폼이 만든 리소스를 정리합니다")}>{t("정리")}</Header>}>
      <SpaceBetween size="l">
        <Alert type="warning" header={t("애드온부터 정리하세요")}>
          {/* 통합 콘솔에는 'AI 에이전트' 애드온 카드가 없다: AI 스택을 지우는 곳(AI 장애 대응 → AI 스택 배포)을 가리킨다 */}
          {tx("Application Signals는 기본 파이프라인 정리와 따로 지웁니다(IAM 역할은 클러스터를 지워도 남습니다). {0}", [unified
            ? t("AI 스택을 배포했다면 AI 장애 대응의 'AI 스택 배포 → 제거'에서 먼저 지우세요. ")
            : t("AI 에이전트는 이 설치의 소유권 기록이 있을 때만 함께 정리합니다. 별도 AI 스택은 AI 에이전트 제거에서 먼저 지우세요. ")])}<Box variant="span"><Button variant="inline-link" onClick={() => go("/addons")}>{t("애드온")}</Button></Box>
        </Alert>
        <Container header={<Header variant="h2">{t("기본 파이프라인")}</Header>}>
          <SpaceBetween size="m">
            <Box>{backend === "eks"
              ? t("지우는 것: EKS의 exporter·Prometheus·Grafana·저장된 지표, 이 설치가 만든 보안 그룹 규칙·피어링·IAM 역할, 이 설치가 만든 AI용 AMP 지표 미러 워크스페이스(있는 경우). 업무용 DB는 지우지 않습니다.")
              : t("지우는 것: AMP 규칙·알림, exporter, Prometheus(Helm), 보안 그룹 규칙·피어링, IAM 역할, AMG, AMP. DB는 지우지 않습니다.")}</Box>
            {backend === "managed" && <Checkbox checked={keep} onChange={({ detail }) => setKeep(detail.checked)}>{t("AMP 워크스페이스(수집한 지표)는 남기기")}</Checkbox>}
            {owned === null ? <Box>{t("클러스터 생성 이력을 확인하고 있습니다…")}</Box> : owned ? (
              <Checkbox checked={delEks} onChange={({ detail }) => setDelEks(detail.checked)}>{t("설치 마법사로 만든 EKS 클러스터도 지우기")}</Checkbox>
            ) : (
              <Alert type="info">{t("이 콘솔이 만든 클러스터가 아니므로 EKS 클러스터는 지우지 않습니다(namespace db-monitoring만 정리).")}</Alert>
            )}
            <SpaceBetween direction="horizontal" size="xs">
              <Button disabled={owned === null || backend === null} onClick={() => run(true)}>{t("정리 계획 보기")}</Button>
              <Button disabled={owned === null || backend === null} variant="primary" onClick={() => setOpen(true)}>{t("정리 실행")}</Button>
            </SpaceBetween>
          </SpaceBetween>
        </Container>
      </SpaceBetween>
      <ConfirmModal visible={open} title={t("기본 파이프라인 정리")} project={project} actionLabel={t("정리 실행")}
        danger={owned && delEks ? t("EKS 클러스터와 수집 파이프라인을 지웁니다. 되돌릴 수 없습니다.") : t("수집 파이프라인(EKS 안의 db-monitoring, AMP·AMG 등)을 지웁니다. 되돌릴 수 없습니다.")}
        onCancel={() => setOpen(false)} onConfirm={(p) => { setOpen(false); run(false, p); }} />
    </ContentLayout>
  );
}
