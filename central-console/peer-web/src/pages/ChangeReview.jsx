import { useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Textarea from "@cloudscape-design/components/textarea";
import { api } from "../api.js";
import { fmtRecordedTime } from "../format.js";
import { FOLLOW_INTERVAL_MS, FOLLOW_LIMIT } from "../deploy-follow.js";
import { performChangeAction } from "../changeAction.js";
import { t, getLang } from "../i18n.js";
import { tx } from "../i18n-jsx.js";
export const LABELS={draft:t("검토 대기"),approved:t("승인 완료"),applying:t("적용 중"),saved_local:t("구성 파일 저장 완료"),recovery_required:t("복구 확인 필요"),recovered:t("로컬 원본 복구 완료")};
export const LIVE={not_applied:t("아직 반영하지 않음"),deploying:t("반영 실행 중"),published_pending:t("게시됨 · 수집 확인 안 됨"),verified:t("반영 확인됨"),partial:t("일부만 확인됨"),requires_redeploy:t("재배포 필요"),failed:t("실패 — 실제 상태 확인 필요"),not_executed:t("실행하지 않음 (클러스터 변경 없음)")};
// E2E4-m1: 변경 이력 표도 상세 화면과 같은 한국어 라벨을 쓴다(모르는 코드는 원문 그대로, 비어 있으면 -).
export const statusLabel=s=>s?(LABELS[s]||s):"-";
export const liveLabel=s=>s?(LIVE[s]||s):"-";
const RETRYABLE=["not_applied","not_executed"];
// 서버 문구의 내부 이름을 화면의 이름으로 바꾼다. 영어 화면에서는 바꾸지 않는다: 서버 문구를 사전(i18n-server-en.js)이
// 문장째 옮기고, 그 영어 문장이 화면의 이름으로 적혀 있다 (여기서 바꾸면 사전의 문장과 달라져 한국어로 남는다)
const participantNote=note=>getLang()==="en"?note:note.replace("상태는 published_pending 입니다.","상태는 게시됨 · 수집 확인 안 됨입니다.").replace("선언된 aurora_postgresql(Aurora PostgreSQL)","등록된 Aurora PostgreSQL");

function PublishPlan({publish,scrape,config}) {
  const where=config?.publish||{};
  const chained=scrape?.commands?.length?[t("# 이어서 수집 대상 게시(기존 관리 대상 제외/재포함). 위 자동 발견 게시 상태가 게시됨·수집 확인 안 됨이거나 예약 게시 작업이 없는 경우에만 실행"),...scrape.commands]:[];
  const lines=[where.workspace?`cd ${where.workspace}`:t("cd <중앙 관리 작업공간>"),...(where.kubeconfig?[`export KUBECONFIG=${where.kubeconfig}`]:[]),...publish.commands,...chained,t("# 게시 버전 확인"),...publish.verify,...(scrape?.verify||[])];
  return <Container header={<Header variant="h3" description={t("대상: {0} · 네임스페이스 {1}", [config?.managed_source?.cluster||t("연결된 클러스터"), publish.namespace])}>{t("운영 반영 범위")}</Header>}><SpaceBetween size="s">
    <Box>{publish.configmap?t("일일 수집기 ConfigMap: {0}에 저장된 설정을 게시합니다.", [publish.configmap]):t("게시할 엔진: {0}. 엔진마다 중앙 ConfigMap 전체를 현재 저장된 구성으로 다시 게시합니다.", [publish.engines?.length?publish.engines.join(", "):"-"])}</Box>
    {!config?.live_writes_enabled&&<Alert type="info" header={t("이 콘솔에서는 운영 반영 실행이 꺼져 있습니다")}>{t("콘솔 스택의 CentralOptionsJson 파라미터에 \"--enable-live-writes\" 를 넣으면 이 화면에서 실행할 수 있습니다. 그 전에는 콘솔 호스트에서 아래 명령을 직접 실행하세요.")}</Alert>}
    <ExpandableSection headerText={t("같은 작업을 호스트에서 직접 실행하는 명령")} defaultExpanded={!config?.live_writes_enabled}><pre className="settings-diff">{lines.join("\n")}</pre></ExpandableSection>
  </SpaceBetween></Container>;
}

function DeployResult({change}) {
  const result=change.deploy_result;
  if(!result)return null;
  const steps=[...(result.steps||[]),...(result.readback||[])];
  return <Container header={<Header variant="h3" description={change.deploy_finished_at?t("완료 시각 {0}", [fmtRecordedTime(change.deploy_finished_at)]):undefined}>{t("운영 반영 결과")}</Header>}><SpaceBetween size="s">
    <StatusIndicator type={change.live_status==="verified"?"success":change.live_status==="failed"?"error":change.live_status==="deploying"?"loading":"warning"}>{LIVE[change.live_status]||change.live_status}</StatusIndicator>
    {(result.published_engines||[]).length>0&&<Box>{tx("게시된 엔진: {0}{1}", [result.published_engines.join(", "), (result.versions||[]).length>0?t(" · 버전 {0}", [result.versions.map(v=>`${v.engine}=${v.version}`).join(", ")]):""])}</Box>}
    {(result.notes||[]).map((note,i)=><Box key={i} color="text-body-secondary">{participantNote(note)}</Box>)}
    {steps.length>0&&<ExpandableSection headerText={t("실행 기록 ({0})", [steps.length])} defaultExpanded={change.live_status!=="published_pending"}>
      <SpaceBetween size="xs">{steps.map((step,i)=><div key={i}>
        <StatusIndicator type={step.ok?"success":"error"}>{step.engine?`${step.engine} · `:""}{step.id}</StatusIndicator>
        <pre className="settings-diff">{(step.argv||[]).join(" ")}{step.detail?`\n→ ${step.detail}`:""}{step.error_tail?`\n${step.error_tail}`:""}</pre>
      </div>)}</SpaceBetween>
    </ExpandableSection>}
  </SpaceBetween></Container>;
}
export default function ChangeReview({change,session,onUpdated,config,disabled=false}) {
  const [reason,setReason]=useState(""); const [busy,setBusy]=useState("");const [error,setError]=useState("");const [notice,setNotice]=useState("");
  const role=session.user.role;
  const selfApproval=change.status==="draft"&&change.created_by===session.user.name;
  const independentRequired=change.approval_policy==="independent_required";
  const alive=useRef(true);
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  // 운영 반영이 끝날 때까지 변경 기록을 다시 읽는다 (deploy-follow.js 설명 참고).
  // 버튼으로 보낸 요청의 응답이 끊긴 경우는 performChangeAction(changeAction.js)이 서버 상태를 다시 읽어 따라간다.
  async function follow() {
    for(let i=0;i<FOLLOW_LIMIT&&alive.current;i++){
      await new Promise(resolve=>setTimeout(resolve,FOLLOW_INTERVAL_MS));
      if(!alive.current)return;
      const data=await api(`/api/changes/${change.id}`);await onUpdated(data.change);
      if(data.change.live_status!=="deploying")return;
    }
    if(alive.current)throw new Error(t("운영 반영 결과를 10분 동안 확인하지 못했습니다. [구성 변경 · 감사 기록]에서 이 변경의 운영 반영 상태를 확인하세요."));
  }
  async function perform(action) {
    setBusy(action);setError("");setNotice("");
    try{const result=await performChangeAction(api,change.id,action,reason,{previous:change});setReason("");if(result.notice)setNotice(result.notice);await onUpdated(result.change);}
    catch(e){setError(e.message);if(e.change)await onUpdated(e.change);}finally{setBusy("");}
  }
  // 화면을 다시 열었는데 운영 반영이 아직 실행 중이면 이어서 지켜본다
  useEffect(()=>{
    if(change.live_status!=="deploying")return;
    setBusy("deploy");follow().catch(e=>{if(alive.current)setError(e.message);}).finally(()=>{if(alive.current)setBusy("");});
  },[change.id]);
  return <Container header={<Header variant="h2" description={t("변경 ID {0}", [change.id])}>{t("변경 검토 및 적용")}</Header>}><SpaceBetween size="m">
    <StatusIndicator type={change.status==="saved_local"?"success":change.status==="recovery_required"?"error":"pending"}>{LABELS[change.status]||change.status}</StatusIndicator>
    <Box>{tx("작성: {0} · 기준 버전: {1} · 사유: {2}", [change.created_by, change.base_revision, change.reason])}</Box>
    {error&&<Alert type="error">{error}</Alert>}
    {busy==="deploy"&&<Alert type="info"><StatusIndicator type="loading">{t("운영 반영을 실행하는 중입니다. 엔진 수에 따라 1~2분 걸립니다. 이 화면을 벗어나도 콘솔 호스트의 작업은 계속되며, 결과는 [구성 변경 · 감사 기록]에 남습니다.")}</StatusIndicator></Alert>}
    {notice&&<Alert type="info">{notice}</Alert>}
    {selfApproval&&<Alert type="warning">{independentRequired?t("작성자는 자신의 변경안을 승인할 수 없습니다. 다른 승인자가 검토해야 합니다."):t("작성자와 승인자가 같습니다. 승인하면 독립 검토 없이 승인한 사실이 감사 기록에 남습니다.")}</Alert>}
    {change.approval_warning&&<Alert type="warning">{change.approval_warning}</Alert>}
    {[...new Set([...(change.plan?.validated?.warnings||[]),...(change.plan?.warnings||[])])].map((note,i)=><Alert key={`warning-${i}`} type="warning">{note}</Alert>)}
    {(change.plan?.notes||[]).map((note,i)=><Box key={i}>{note}</Box>)}
    <ExpandableSection headerText={t("파일 변경 내역 ({0})", [change.diff?.length||0])} defaultExpanded>
      <SpaceBetween size="s">{(change.diff||[]).map(row=><div key={row.path}><Box variant="strong">{row.path}</Box><pre className="settings-diff" data-i18n-skip="">{row.text}</pre></div>)}</SpaceBetween>
    </ExpandableSection>
    {change.status!=="saved_local"&&<FormField label={change.status==="draft"?t("승인 사유"):t("저장 사유")} constraintText={t("3자 이상 입력하세요. 승인과 파일 저장은 별도 단계입니다.")}><Textarea ariaLabel={change.status==="draft"?t("승인 사유"):t("저장 사유")} value={reason} onChange={({detail})=>setReason(detail.value)} rows={2}/></FormField>}
    {change.status==="draft"&&<Button variant="primary" disabled={disabled||(selfApproval&&independentRequired)||!["admin","approver"].includes(role)||reason.trim().length<3||!!busy} loading={busy==="approve"} onClick={()=>perform("approve")}>{t("변경안 승인")}</Button>}
    {change.status==="approved"&&<Button variant="primary" disabled={disabled||role!=="admin"||reason.trim().length<3||!!busy} loading={busy==="apply"} onClick={()=>perform("apply")}>{t("승인된 구성 저장")}</Button>}
    {change.status==="saved_local"&&<Alert type="info" header={t("파일 저장 완료 · 운영 반영은 별도")}>{tx("현재 구성 버전에 저장했으며 새로 읽어 확인했습니다. 운영 상태: {0}. 저장만으로는 배포된 수집기·액션 실행기에 반영되지 않습니다.", [LIVE[change.live_status]||change.live_status||LIVE.not_applied])}</Alert>}
    {change.status==="saved_local"&&change.plan?.publish&&RETRYABLE.includes(change.live_status||"not_applied")&&<PublishPlan publish={change.plan.publish} scrape={change.plan.scrape_publish} config={config}/>}
    <DeployResult change={change}/>
    {change.live_status==="published_pending"&&<Container header={<Header variant="h3" actions={<Button disabled={disabled||!!busy} onClick={async()=>{setBusy("observe");try{await onUpdated((await api(`/api/changes/${change.id}`)).change);}catch(e){setError(e.message);}finally{setBusy("");}}}>{t("개별 지표 관측 조회")}</Button>}>{t("수집 확인 안 됨 · 개별 지표 관측")}</Header>}><SpaceBetween size="s">
      {(change.metric_observation?.notes||[t("게시 확인과 수집 확인은 별도입니다. 조회해도 게시 완료 상태는 실제 수집 완료를 뜻하지 않습니다."),t("수집 확인까지 예약 작업 10분, 조회 값의 재사용 최대 1시간, 표본 수집 주기에 따른 대기가 있을 수 있습니다.")]).map((note,i)=><Box key={i}>{participantNote(note)}</Box>)}
      {(change.metric_observation?.items||[]).map((row,i)=><div key={i}><StatusIndicator type={row.status==="observed"?"success":"warning"}>{row.label} · {row.metric}</StatusIndicator><Box>{row.scope?.db_instance} · {row.last_sample_at?t("마지막 표본 {0}", [fmtRecordedTime(row.last_sample_at)]):row.reason}</Box></div>)}
    </SpaceBetween></Container>}
    {change.status==="saved_local"&&change.plan?.live_supported&&config?.live_writes_enabled&&<><FormField label={t("운영 반영 사유")}><Textarea ariaLabel={t("운영 반영 사유")} value={reason} onChange={({detail})=>setReason(detail.value)} rows={2}/></FormField><Button disabled={disabled||role!=="admin"||reason.trim().length<3||!!busy||!RETRYABLE.includes(change.live_status||"not_applied")} loading={busy==="deploy"} onClick={()=>perform("deploy")}>{t("승인된 운영 반영 실행")}</Button></>}
  </SpaceBetween></Container>;
}
