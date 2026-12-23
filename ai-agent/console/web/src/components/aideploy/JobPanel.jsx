// 배포·제거 작업 하나: 상태, 단계별 결과(스택, 실패 이벤트), 로그.
// 로그는 2초마다 이어 받는다 (offset). 작업이 끝났고 새 글이 없으면 멈춘다. 화면에는 마지막 400,000자만 둔다.
// 설치 화면의 작업 화면은 설치 API 로 묶여 있어 따로 둔다. 조회 재시도 규칙(startPolling)과 상태 표시는 같이 쓴다.
import { useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import Toggle from "@cloudscape-design/components/toggle";
import { startPolling } from "@installer-ui/polling.js";
import StateBadge from "@installer-ui/components/StateBadge.jsx";
import { api } from "../../api.js";
import { fmtTime } from "../../format.js";
import {
  CANCEL_NOTE, LOG_INTERVAL_MS, appendLog, errorText, jobCancelPath, jobIsActive, jobLogPath, jobPath, jobTitle, retainedLines, shouldContinueLog,
  stepBadge,
} from "../../ai-deploy-model.js";
import { t, getLang } from "../../i18n.js";

// 영어 상태 문구("Succeeded")는 한국어("성공")보다 길다: 아이콘과 한 줄에 놓이게 결과 칸을 넓힌다
const EN = getLang() === "en";

function StepState({ status }) {
  const badge = stepBadge(status);
  return <StateBadge state={badge.state}>{badge.label}</StateBadge>;
}

// 단계별 결과 (명세 13.6 의 steps). 실패한 단계는 CloudFormation 의 실패 이벤트를 함께 보여 준다.
export function StepTable({ steps }) {
  return (
    <Table variant="embedded" wrapLines items={steps || []} trackBy="id" empty={t("아직 기록된 단계가 없습니다.")}
      columnDefinitions={[
        { id: "title", header: t("단계"), width: 220, minWidth: 170, cell: (s) => s.title || s.id },
        { id: "status", header: t("결과"), width: EN ? 150 : 110, minWidth: EN ? 140 : 100, cell: (s) => <StepState status={s.status} /> },
        // 스택 상태 (UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS) 와 실패 이벤트의 사유 (DB 주소, ARN) 는 띄어쓰기 없는 긴
        // 낱말이다: 낱말 안에서도 줄을 바꾸지 않으면 표가 화면보다 넓어져 내용 칸이 오른쪽에서 잘린다 (실환경 2026-12-04).
        // .md (styles.css) 는 overflow-wrap: anywhere 인 기존 클래스다
        { id: "stack", header: t("스택"), width: 240, minWidth: 170,
          cell: (s) => (s.stack?.name ? <div className="md"><Box>{s.stack.name}</Box><Box variant="small" color="text-body-secondary">{s.stack.status || t("상태 확인 전")}</Box></div> : "-") },
        { id: "detail", header: t("내용"), minWidth: 280, cell: (s) => (
          <div className="md">
            <SpaceBetween size="xxs">
              <Box>{s.detail || "-"}</Box>
              {(s.events || []).length > 0 && <ul className="md-list">
                {s.events.map((e, i) => <li key={`${e.logical_id}:${i}`}>{e.logical_id} ({e.type}) {e.status}{e.reason ? `: ${e.reason}` : ""}</li>)}
              </ul>}
            </SpaceBetween>
          </div>
        ) },
      ]} />
  );
}

export function JobResult({ result }) {
  if (!result) return null;
  const type = result.status === "succeeded" ? "success" : result.status === "running" ? "info" : result.status === "cancelled" ? "warning" : "error";
  const kept = [...(result.retained_buckets || []).map((name) => t("S3 버킷 {0} (롤백 뒤에도 남음)", [name])), ...retainedLines(result.retained)];
  return (
    <SpaceBetween size="m">
      {Boolean(result.summary) && <Alert type={type}>{result.summary}</Alert>}
      <StepTable steps={result.steps} />
      {kept.length > 0 && <Alert type="info" header={t("지워지지 않고 남은 리소스 (직접 정리)")}>
        <ul className="md-list">{kept.map((line) => <li key={line}>{line}</li>)}</ul>
      </Alert>}
    </SpaceBetween>
  );
}

// 받은 값만 그린다 (조회는 아래 JobPanel 이 맡는다)
export function JobView({ job, log = "", follow = true, onFollow, onCancel, cancelling = false, canCancel = true, stale = false, error = null,
  embedded = false, preRef, actions }) {
  const active = jobIsActive(job);
  return (
    <SpaceBetween size="l">
      {error && <Alert type="error" header={t("작업을 불러오지 못했습니다")}>{errorText(error)}</Alert>}
      {stale && <Alert type="warning">{t("진행 상태와 로그에 다시 연결하는 중입니다. 현재 화면은 마지막으로 확인한 결과입니다.")}</Alert>}
      <Container header={<Header variant="h2"
        actions={<SpaceBetween direction="horizontal" size="xs">
          {active && canCancel && <Button loading={cancelling} disabled={job?.status === "cancelling"} onClick={onCancel}>{t("취소")}</Button>}
          {actions}
        </SpaceBetween>}>{embedded ? t("진행 중인 작업") : t("작업 상태")}</Header>}>
        <KeyValuePairs columns={4} items={[
          { label: t("작업"), value: jobTitle(job) },
          { label: t("상태"), value: <StateBadge state={job?.status} /> },
          { label: t("현재 단계"), value: job?.step || "-" },
          { label: t("요청자"), value: job?.by || "-" },
          { label: t("시작"), value: job?.started ? fmtTime(job.started) : "-" },
          { label: t("종료"), value: job?.ended ? fmtTime(job.ended) : "-" },
          { label: t("종료 코드"), value: job?.exit_code ?? "-" },
        ]} />
      </Container>
      {job?.result && <Container header={<Header variant="h2">{t("단계별 결과")}</Header>}><JobResult result={job.result} /></Container>}
      <Container header={<Header variant="h2" description={t("계정 ID와 비밀 값은 서버에서 가려진 채로 옵니다.")}
        actions={<Toggle checked={follow} onChange={({ detail }) => onFollow?.(detail.checked)}>{t("끝까지 따라가기")}</Toggle>}>{t("로그")}</Header>}>
        <pre ref={preRef} className="joblog">{log || (job && !active ? t("기록된 로그가 없습니다.") : t("로그를 기다리는 중…"))}</pre>
      </Container>
    </SpaceBetween>
  );
}

export default function JobPanel({ id, notify, onEnded, embedded = false, canCancel = true, actions }) {
  const [job, setJob] = useState(null);
  const [log, setLog] = useState("");
  const [follow, setFollow] = useState(true);
  const [stale, setStale] = useState(false);
  const [error, setError] = useState(null);
  const [cancelling, setCancelling] = useState(false);
  const offset = useRef(0);
  const pre = useRef(null);
  const ended = useRef(onEnded);
  ended.current = onEnded;

  useEffect(() => {
    offset.current = 0;
    setLog(""); setJob(null); setError(null); setStale(false);
    const path = jobPath(id);
    if (!path) { setError({ code: "not_found" }); return undefined; }
    let wasActive = false;
    let reported = false;
    return startPolling({
      read: () => Promise.all([api(path), api(jobLogPath(id, offset.current))]),
      onData: ([record, chunk]) => {
        setJob(record);
        if (chunk.text) setLog((text) => appendLog(text, chunk.text));
        if (Number.isSafeInteger(chunk.next) && chunk.next >= offset.current) offset.current = chunk.next;
        if (jobIsActive(record)) wasActive = true;
        else if (wasActive && !reported) { reported = true; ended.current?.(record); }   // 끝나는 순간에 한 번: 상태와 콘솔 연결을 다시 읽게 한다
      },
      onRecovered: () => setStale(false),
      onTransientError: () => setStale(true),
      onError: (e) => { setStale(false); setError(e); },
      interval: LOG_INTERVAL_MS,
      shouldContinue: ([record, chunk]) => shouldContinueLog(record, chunk),
    });
  }, [id]);

  useEffect(() => { if (follow && pre.current) pre.current.scrollTop = pre.current.scrollHeight; }, [log, follow]);

  const cancel = async () => {
    const path = jobCancelPath(id);
    if (!path) return;
    setCancelling(true);
    try {
      const { message, ...record } = await api(path, { method: "POST", body: {} });
      setJob((current) => ({ ...current, ...record }));           // 응답에는 단계별 결과가 없다: 이미 받은 것은 남긴다
      notify?.("info", message || CANCEL_NOTE);
    } catch (e) { notify?.("error", errorText(e)); } finally { setCancelling(false); }
  };

  return <JobView job={job} log={log} follow={follow} onFollow={setFollow} onCancel={cancel} cancelling={cancelling} canCancel={canCancel}
    stale={stale} error={error} embedded={embedded} preRef={pre} actions={actions} />;
}
