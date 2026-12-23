import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { MODULES, moduleCapability, navigate } from "../shell-model.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

export default function Workspace({ config, reload, loading }) {
  return <ContentLayout header={<Header variant="h1"
    description={t("모니터링 설치부터 설정 관리와 AI 장애 조사까지 같은 콘솔에서 진행합니다.")}
    actions={<Button iconName="refresh" loading={loading} onClick={reload}>{t("연결 상태 새로고침")}</Button>}>
    {t("운영 작업 공간")}
  </Header>}>
    <SpaceBetween size="l">
      <div className="workspace-modules">
        {MODULES.map((module) => {
          const capability = moduleCapability(config, module.id);
          return <Container key={module.id} header={<Header variant="h2">{module.title}</Header>}>
            <div className="workspace-module">
              <StatusIndicator type={capability.loading ? "loading" : capability.ready ? (module.id === "agent" ? "success" : "info") : "pending"}>
                {capability.loading ? t("확인 중") : capability.ready ? (module.id === "agent" ? t("사용 가능") : t("연결 구성됨")) : module.id === "agent" && capability.deploymentPending ? t("AI 스택 배포 대기") : capability.enabled ? t("연결 확인 필요") : t("서비스 연결 필요")}
              </StatusIndicator>
              <Box>{module.description}</Box>
              {module.id === "installer" && capability.enabled && capability.can_write === false &&
                <Box color="text-body-secondary">{t("현재 로그인은 설치 상태를 조회할 수 있습니다. 배포와 변경에는 설치 권한이 필요합니다.")}</Box>}
              <Button href={module.href} onFollow={(event) => { event.preventDefault(); navigate(module.href); }}>{tx("{0} 열기", [module.title])}</Button>
            </div>
          </Container>;
        })}
      </div>
      <Alert type="info" header={t("서비스별 관리 대상을 확인하세요")}>
        {t("중앙 관리는 설치 마법사의 기본 배포에 자동으로 연결되어 그 배포의 설정을 관리합니다. AI 조사 대상은 ‘AI 스택 배포’에서 정합니다. ‘이 콘솔이 모니터링하는 DB’로 배포했으면 설치 마법사로 모니터링하는 DB가 조사 대상이고, 접두사 방식으로 배포했으면 그 접두사로 시작하는 DB여서 설치 마법사에서 고른 DB와 다를 수 있습니다. 각 화면에서 관리 대상을 확인하세요. ‘연결 구성됨’은 서버 연결 설정이 있다는 뜻이며, 실제 AWS 조회·설치 결과는 해당 화면에서 확인합니다.")}
      </Alert>
      <Container header={<Header variant="h2">{t("작업별 시작 위치")}</Header>}>
        <SpaceBetween size="m">
          <Box>{tx("{0}에서 모니터링 환경을 배포하거나 기존 설치와 애드온 상태를 확인합니다.", [<b>{t("설치 · 배포")}</b>])}</Box>
          <Box>{tx("{0}에서 연결한 작업공간의 DB 감시 대상, 수집 방식과 알람을 설정합니다.", [<b>{t("중앙 관리")}</b>])}</Box>
          <Box>{tx("{0}에서 연결된 조사 대상의 DB 상태를 확인하고 증상을 입력해 조사를 진행합니다.", [<b>{t("AI 장애 대응")}</b>])}</Box>
        </SpaceBetween>
      </Container>
    </SpaceBetween>
  </ContentLayout>;
}

export function ModuleUnavailable({ moduleId, capability, reload, loading }) {
  const module = MODULES.find((item) => item.id === moduleId);
  return <ContentLayout header={<Header variant="h1">{module?.title || t("서비스")}</Header>}>
    <Alert type={(moduleId === "agent" && capability.deploymentPending) || !capability.enabled ? "info" : "warning"} header={moduleId === "agent" && capability.deploymentPending ? t("AI 스택 배포를 기다리고 있습니다") : capability.enabled ? t("서비스 연결을 확인하세요") : t("이 서비스가 아직 연결되지 않았습니다")}
      action={<Button loading={loading} onClick={reload}>{t("다시 확인")}</Button>}>
      <SpaceBetween size="s">
        <Box>{moduleId === "agent" && capability.deploymentPending
          ? t("AI 스택 배포(4장)가 끝나면 연결됩니다. 진행 상황은 AI 스택 배포 화면에서 확인하세요.")
          : capability.error || (moduleId === "agent"
            ? t("AI 조사 서비스를 연결한 뒤 사용할 수 있습니다. 설치 · 배포와 중앙 관리는 각각의 연결 상태에 따라 먼저 사용할 수 있습니다.")
            : t("이 콘솔의 서비스 연결 설정을 확인한 뒤 다시 시도하세요."))}</Box>
        <Button variant="link" href="#/home" onFollow={(event) => { event.preventDefault(); navigate("#/home"); }}>{t("운영 작업 공간으로 이동")}</Button>
      </SpaceBetween>
    </Alert>
  </ContentLayout>;
}
