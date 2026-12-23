// AI 스택 배포: 상태 · 배포 마법사 · 작업 기록 · 작업 상세 · 제거.
// /api/ai-deploy/* 만 쓰므로 AI 백엔드가 연결되지 않은 콘솔에서도 열린다 (App.jsx 가 연결 상태 분기보다 먼저 그린다).
// 어느 화면인지는 셸이 해석한 route.sub · route.id 로 정한다. 여기서 조회·요청을 맡고, 화면 조각(components/aideploy)은 받은 값만 그린다.
import { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import { api } from "../api.js";
import {
  AI_DEPLOY_API, AI_DEPLOY_HREF, CANCEL_NOTE, REVIEW_STEP, STATUS_INTERVAL_MS, TEXT, entryBlock, errorText, isJobId, isUnavailable, jobCancelPath,
  jobPath, shouldPollStatus, stepForField, viewState,
} from "../ai-deploy-model.js";
import { moduleCapability, navigate } from "../shell-model.js";
import DeployWizard from "../components/aideploy/DeployWizard.jsx";
import JobHistory from "../components/aideploy/JobHistory.jsx";
import JobPanel from "../components/aideploy/JobPanel.jsx";
import RemovePanel from "../components/aideploy/RemovePanel.jsx";
import StatusPanel from "../components/aideploy/StatusPanel.jsx";
import { t } from "../i18n.js";

// 마법사가 시작할 단계. "다시 실행"은 저장된 입력으로 검토 단계에서 시작한다.
// 셸이 경로마다 화면을 새로 만들기 때문에(ModuleBoundary key) 상태가 아니라 모듈에 둔다. 새로 고침하면 첫 단계다.
let wizardEntry = 0;

// 들어갈 수 없는 화면 (권한 없음, 지금 상태에서 할 수 없는 일)
function Blocked({ title, text }) {
  return (
    <ContentLayout header={<Header variant="h1">{title}</Header>}>
      <Alert type="info">
        <SpaceBetween size="xs">
          <Box>{text}</Box>
          <Link href={AI_DEPLOY_HREF.status}>{t("배포 상태로 돌아가기")}</Link>
        </SpaceBetween>
      </Alert>
    </ContentLayout>
  );
}

export default function AiDeploy({ route, config, notify, reloadConfig }) {
  const [status, setStatus] = useState(null);
  const [error, setError] = useState(null);
  const [revision, setRevision] = useState(0);
  const [busyAction, setBusyAction] = useState("");
  const [lastJob, setLastJob] = useState(null);
  const synced = useRef(null);
  const sub = route.sub || "status";

  // 배포 상태. 스스로 바뀌는 상태(배포 중·제거 중·다른 작업 진행 중)에서만 주기적으로 다시 읽는다.
  useEffect(() => {
    let stopped = false;
    let timer;
    const load = async () => {
      try {
        const body = await api(AI_DEPLOY_API.status);
        if (stopped) return;
        setStatus(body);
        setError(null);
        if (shouldPollStatus(body)) timer = setTimeout(load, STATUS_INTERVAL_MS);
      } catch (e) {
        if (stopped) return;
        setError(e);
        if (e.retryable && !isUnavailable(e)) timer = setTimeout(load, STATUS_INTERVAL_MS * 3);
      }
    };
    load();
    return () => { stopped = true; clearTimeout(timer); };
  }, [revision]);
  const refresh = useCallback(() => setRevision((r) => r + 1), []);

  // 이 화면이 본 연결 상태와 셸이 아는 연결 상태가 다르면 셸의 설정을 다시 읽는다: 배포가 끝나면 다른 AI 화면이 바로 열리고,
  // 제거가 시작되면 바로 닫힌다. 같은 값에 대해서는 한 번만 요청한다.
  const connected = status ? status.connection?.ready === true : null;
  const shellReady = moduleCapability(config, "agent").ready === true;
  useEffect(() => {
    if (connected === null || connected === shellReady) { synced.current = null; return; }
    if (synced.current === connected) return;
    synced.current = connected;
    reloadConfig?.();
  }, [connected, shellReady, reloadConfig]);

  // 실패·중단된 배포: 마지막 작업의 단계별 결과(실패한 스택 이벤트)를 상태 화면에 함께 보여 준다
  const lastId = status?.state === "incomplete" && status.can_deploy ? status.job?.last?.id : null;
  useEffect(() => {
    setLastJob(null);
    const path = jobPath(lastId);
    if (!path) return undefined;
    let alive = true;
    api(path).then((record) => { if (alive) setLastJob(record); }).catch(() => {});     // 없어도 상태 화면은 그대로 쓸 수 있다
    return () => { alive = false; };
  }, [lastId]);

  useEffect(() => (sub === "wizard" ? () => { wizardEntry = 0; } : undefined), [sub]);

  const openWizard = (step) => { wizardEntry = step; navigate(AI_DEPLOY_HREF.wizard); };
  const jobEnded = useCallback(() => { refresh(); reloadConfig?.(); }, [refresh, reloadConfig]);

  const request = async (id, run) => {
    setBusyAction(id);
    try { await run(); }
    catch (e) { notify("error", errorText(e)); refresh(); }
    finally { setBusyAction(""); }
  };

  const act = (id) => {
    // "다시 배포"(끝나지 않은 제거 뒤)는 검토 단계로 바로 가지 않는다: 첫 단계부터 입력을 다시 확인하게 한다
    if (id === "start" || id === "edit" || id === "redeploy" || id === "deployAgain") return openWizard(0);
    if (id === "rerun") return openWizard(REVIEW_STEP);
    if (id === "remove" || id === "resumeRemove") return navigate(AI_DEPLOY_HREF.remove);
    if (id === "investigate") return navigate(AI_DEPLOY_HREF.investigations);
    if (id === "refresh") return refresh();
    if (id === "reconnect") {
      return request(id, async () => {
        const { connection } = await api(AI_DEPLOY_API.reconnect, { method: "POST", body: {} });
        setStatus((s) => (s ? { ...s, connection } : s));
        if (connection?.ready) notify("success", t("AI 백엔드에 연결했습니다 (조사 대상 {0}개).", [Number(connection.targets) || 0]));
        else notify("warning", t("연결을 새로 고쳤지만 AI 백엔드에 아직 연결되지 않았습니다. 스택 상태를 확인하세요."));
        refresh();
        reloadConfig?.();
      });
    }
    if (id === "cancel") {
      return request(id, async () => {
        const path = jobCancelPath(status?.job?.current?.id);
        if (!path) return;
        const { message } = await api(path, { method: "POST", body: {} });
        notify("info", message || CANCEL_NOTE);
        refresh();
      });
    }
    return undefined;
  };

  const recover = (confirm) => request("recover", async () => {
    setStatus(await api(AI_DEPLOY_API.recover, { method: "POST", body: { confirm } }));
    notify("success", t("이 콘솔로 가져왔습니다. AI 연결을 새로 고칩니다."));
    reloadConfig?.();
  });

  const view = viewState(status, error);
  const settled = !["loading", "unavailable", "error"].includes(view.kind);
  const currentId = status?.job?.current?.id;

  if (sub === "status" || !settled) {
    const jobView = settled && view.canDeploy && isJobId(currentId)
      ? <JobPanel id={currentId} notify={notify} onEnded={jobEnded} embedded canCancel={false} /> : null;
    return <StatusPanel status={status} error={error} busyAction={busyAction} lastJob={lastJob} jobView={jobView} onAction={act} onRecover={recover} />;
  }

  if (!view.canDeploy) {
    return <Blocked title={TEXT.title} text={TEXT.forbidden} />;
  }
  if (sub === "wizard") {
    const block = entryBlock(status, "deploy");
    if (block) return <Blocked title={t("AI 스택 배포 마법사")} text={block} />;
    return (
      <ContentLayout header={<Header variant="h1" description={t("환경 {0} · 리전 {1}. 환경 이름은 이 콘솔의 값으로 고정됩니다.", [status.env_name, status.region])}>{t("AI 스택 배포 마법사")}</Header>}>
        <DeployWizard status={status} notify={notify} initialStep={wizardEntry} onChanged={refresh} />
      </ContentLayout>
    );
  }
  if (sub === "remove") {
    const block = entryBlock(status, "remove");
    if (block) return <Blocked title={t("AI 스택 제거")} text={block} />;
    return <RemovePanel notify={notify} onChanged={refresh} onField={(field) => openWizard(stepForField(field) ?? 0)} />;
  }
  if (sub === "job") {
    return (
      <ContentLayout header={<Header variant="h1" description={t("작업 ID {0}", [route.id])}>{t("AI 스택 배포 작업")}</Header>}>
        <JobPanel id={route.id} notify={notify} onEnded={jobEnded} actions={<SpaceBetween direction="horizontal" size="xs">
          <Button href={AI_DEPLOY_HREF.jobs}>{t("작업 기록")}</Button>
          <Button href={AI_DEPLOY_HREF.status}>{t("배포 상태")}</Button>
        </SpaceBetween>} />
      </ContentLayout>
    );
  }
  if (sub === "jobs") {
    return (
      <ContentLayout header={<Header variant="h1" description={t("이 콘솔에서 실행한 AI 스택 배포·제거 작업입니다.")}>{t("AI 스택 배포 작업 기록")}</Header>}>
        <JobHistory />
      </ContentLayout>
    );
  }
  return <Box padding="l"><Spinner /> {t("화면을 준비하고 있습니다.")}</Box>;
}
