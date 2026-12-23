import {useEffect, useState} from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Toggle from "@cloudscape-design/components/toggle";
import {api} from "../api.js";
import {fmtRecordedTime} from "../format.js";
import {identifierExample, runtimeNotice} from "../thresholdDisplay.js";
import { t as tr } from "../i18n.js";
import { tx as trx } from "../i18n-jsx.js";

const numeric = value => value.trim() !== "" && Number.isFinite(Number(value));
const STATUS_POLL_MS = 10000;
const STATE = {running:["success",tr("실행 중")],stopped:["stopped",tr("중지됨")],waiting:["pending",tr("다시 시작 대기")],unknown:["info",tr("확인할 수 없음")]};
const REASON = {absolute:tr("절대 임계치"),increase:tr("증가율"),decrease:tr("감소율")};
const SOURCE = {amp:"Amazon Managed Prometheus",prometheus:tr("콘솔 호스트의 로컬 Prometheus 연결"),none:tr("없음")};
const when = value => fmtRecordedTime(value, tr("기록 없음"));

// 트리거 관리자가 기록한 실행 상태. 상태 파일만 읽으므로 주기적으로 불러도 AWS 호출이 없다.
function Runtime({initial}) {
  const [runtime,setRuntime]=useState(initial);
  useEffect(()=>{setRuntime(initial);},[initial]);
  useEffect(()=>{
    let stopped=false;
    const timer=setInterval(async()=>{try{const r=await api("/api/ai-thresholds/status");if(!stopped)setRuntime(r.runtime);}catch{/* 다음 주기에 다시 읽는다 */}},STATUS_POLL_MS);
    return()=>{stopped=true;clearInterval(timer);};
  },[]);
  if(!runtime)return null;
  const guidance=runtimeNotice(runtime);
  const [type,label]=guidance?["info",guidance.header]:STATE[runtime.state]||STATE.unknown;
  const last=runtime.last_trigger, notice=runtime.last_notice, exit=runtime.last_exit;
  return <Container header={<Header variant="h2" description={tr("임계치를 넘으면 AI 스택의 인시던트 워크플로를 시작합니다. 조사 결과는 AI 장애 대응 목록에 나타납니다.")}>{tr("자동 분석 실행 상태")}</Header>}><SpaceBetween size="m">
    <StatusIndicator type={type}>{label}</StatusIndicator>
    {guidance&&<Alert type={guidance.type} header={guidance.header}>{guidance.message}{guidance.details?.length>0&&<ExpandableSection headerText={tr("자세히 보기")}><ul className="plain-list">{guidance.details.map((text,i)=><li key={i}>{text}</li>)}</ul></ExpandableSection>}</Alert>}
    {!guidance&&runtime.reasons?.length>0&&<Alert type={runtime.state==="running"?"info":"warning"} header={runtime.state==="running"?tr("참고"):tr("자동 분석이 실행되고 있지 않습니다")}><ul className="plain-list">{runtime.reasons.map((text,i)=><li key={i}>{text}</li>)}</ul></Alert>}
    {runtime.configured&&<ColumnLayout columns={3} variant="text-grid">
      <div><Box variant="awsui-key-label">{tr("지표 소스")}</Box><Box>{SOURCE[runtime.metrics?.kind]||tr("확인 전")}</Box>{runtime.metrics?.endpoint&&<Box color="text-body-secondary" fontSize="body-s">{runtime.metrics.endpoint}</Box>}</div>
      <div><Box variant="awsui-key-label">{tr("인시던트 워크플로")}</Box><Box>{runtime.dispatch?.resolved?runtime.dispatch.state_machine:guidance?.message||tr("연결되지 않음")}</Box><Box color="text-body-secondary" fontSize="body-s">{trx("알림 주제 {0}", [runtime.dispatch?.notify_topic?tr("연결됨"):tr("없음(기록만 남김)")])}</Box></div>
      <div><Box variant="awsui-key-label">{tr("마지막 수집 확인")}</Box><Box>{when(runtime.heartbeat_at)}</Box><Box color="text-body-secondary" fontSize="body-s">{trx("시작 {0}", [when(runtime.started_at)])}</Box></div>
    </ColumnLayout>}
    {last&&<div><Box variant="awsui-key-label">{tr("마지막 트리거")}</Box>
      <Box>{when(last.at)} · {last.db_identifier||last.server_id} · {(last.metrics||[]).map(m=>`${m.id}(${m.types.map(t=>REASON[t]||t).join(", ")})`).join(", ")||tr("정기 분석")}</Box>
      {last.execution_arn&&<Box color="text-body-secondary" fontSize="body-s">{trx("워크플로 실행: {0}", [last.execution_arn])}</Box>}
      {last.error&&<StatusIndicator type="error">{last.error}</StatusIndicator>}
      {last.symptom&&<Box color="text-body-secondary" fontSize="body-s">{last.symptom}</Box>}</div>}
    {notice&&<div><Box variant="awsui-key-label">{tr("마지막 알림")}</Box><Box>{when(notice.at)} · {notice.kind} · {notice.server_id}</Box>{(notice.message||notice.metric)&&<Box color="text-body-secondary" fontSize="body-s">{notice.message||`${notice.metric} = ${notice.value}`}</Box>}</div>}
    {exit&&<ExpandableSection headerText={tr("지난 비정상 종료 ({0}, 종료 코드 {1})", [when(exit.at), exit.code])}><pre className="settings-diff">{(exit.log_tail||[]).join("\n")}</pre></ExpandableSection>}
    {runtime.log_file&&<Box color="text-body-secondary" fontSize="body-s">{trx("로그: {0}", [runtime.log_file])}</Box>}
  </SpaceBetween></Container>;
}

// 대상 추가·삭제와 자동 분석 사용 여부. 모두 변경안 → 승인 → 저장을 거친다.
function Targets({data, disabled, onDraft, beforeSwitch, hasDraft}) {
  const engines=(data.engines||[]).map(e=>({value:e.value,label:e.label}));
  const blank={engine:engines[0]?.value||"",identifier:"",account_id:data.defaults?.account_id||"",region:data.defaults?.region||"",enable:!data.enabled};
  const [adding,setAdding]=useState(false);const [form,setForm]=useState(blank);const [pending,setPending]=useState("");const [enabledDraft,setEnabledDraft]=useState(null);
  useEffect(()=>{setAdding(false);setForm(blank);setPending("");setEnabledDraft(null);},[data]);
  useEffect(()=>{if(!hasDraft)setEnabledDraft(null);},[hasDraft]);
  const errors={
    identifier:/^[A-Za-z][A-Za-z0-9-]{0,62}$/.test(form.identifier)?"":tr("영문자로 시작하는 영문·숫자·하이픈 1~63자 (Aurora 는 클러스터 식별자)"),
    account_id:/^[0-9]{12}$/.test(form.account_id)?"":tr("숫자 12자리"),
    region:/^[a-z]{2}(-[a-z]+)+-[0-9]$/.test(form.region)?"":tr("예: ap-northeast-2"),
  };
  function draft(action,label){setPending(label);onDraft({section:"ai_thresholds",payload:{source_hash:data.source_hash,action}});}
  function change(next){
    setForm(next);
    const bad=!/^[A-Za-z][A-Za-z0-9-]{0,62}$/.test(next.identifier)||!/^[0-9]{12}$/.test(next.account_id)||!/^[a-z]{2}(-[a-z]+)+-[0-9]$/.test(next.region);
    setPending(tr("대상 추가"));
    onDraft({section:"ai_thresholds",invalid:bad,payload:{source_hash:data.source_hash,action:{type:"add_target",engine:next.engine,identifier:next.identifier,account_id:next.account_id,region:next.region,...(next.enable&&!data.enabled?{enable:true}:{})}}});
  }
  const engine=(data.engines||[]).find(e=>e.value===form.engine);
  return <Container header={<Header variant="h2" description={tr("대상을 추가하면 엔진별 기본 지표와 예시 임계치가 설정 파일에 기록됩니다. 임계치는 아래에서 고칩니다.")}
    actions={<SpaceBetween direction="horizontal" size="xs">
      <Toggle checked={enabledDraft??!!data.enabled} disabled={disabled||(!data.enabled&&!data.targets.length)||adding} onChange={({detail})=>{if(beforeSwitch()){setEnabledDraft(detail.checked);draft({type:"set_enabled",enabled:detail.checked},detail.checked?tr("자동 분석 켜기"):tr("자동 분석 끄기"));}}}>{tr("자동 분석 사용")}</Toggle>
      <Button disabled={disabled||adding||!engines.length} onClick={()=>{if(beforeSwitch()){setAdding(true);setForm(blank);setPending("");}}}>{tr("대상 추가")}</Button>
    </SpaceBetween>}>{tr("AI 분석 대상")}</Header>}><SpaceBetween size="m">
    {pending&&!adding&&hasDraft&&<Alert type="info">{trx("‘{0}’ 변경안을 준비했습니다. 화면의 선택만 바뀌었으며 아직 저장되지 않았습니다. 아래에서 사유를 입력하고 변경안을 생성하세요.", [pending])}</Alert>}
    {!data.targets.length&&!adding&&<Box color="text-body-secondary">{tr("등록된 대상이 없습니다. ‘대상 추가’로 감시할 DB 를 등록하세요. 대상이 없으면 자동 분석을 켤 수 없습니다.")}</Box>}
    {data.targets.map(t=><div key={t.key}><SpaceBetween direction="horizontal" size="m" alignItems="center">
      <Box variant="strong">{t.db_identifier||t.server_id}</Box><Box color="text-body-secondary">{t.server_id}</Box><Box color="text-body-secondary">{trx("지표 {0}개: {1}", [t.metrics.length, t.metrics.map(m=>m.id).join(", ")])}</Box>
      <Button variant="inline-link" disabled={disabled||adding} onClick={()=>{if(beforeSwitch())draft({type:"remove_target",server_id:t.server_id},tr("{0} 삭제", [t.db_identifier||t.server_id]));}}>{tr("삭제")}</Button>
    </SpaceBetween></div>)}
    {adding&&<SpaceBetween size="m">
      <ColumnLayout columns={2}>
        <FormField label={tr("DB 엔진")}><Select ariaLabel={tr("추가할 대상의 DB 엔진")} options={engines} selectedOption={engines.find(e=>e.value===form.engine)||null} onChange={({detail})=>change({...form,engine:detail.selectedOption.value})}/></FormField>
        <FormField label={tr("DB 식별자")} description={tr("수집기가 붙인 DB 식별자와 같아야 합니다. 설치 마법사로 등록한 Aurora는 클러스터 식별자를 입력하세요.")} errorText={form.identifier?errors.identifier:""}><Input ariaLabel={tr("추가할 대상의 DB 식별자")} value={form.identifier} placeholder={identifierExample(form.engine)} onChange={({detail})=>change({...form,identifier:detail.value.trim()})}/></FormField>
        <FormField label={tr("AWS 계정 ID")} errorText={form.account_id?errors.account_id:""}><Input ariaLabel={tr("추가할 대상의 AWS 계정 ID")} value={form.account_id} onChange={({detail})=>change({...form,account_id:detail.value.trim()})}/></FormField>
        <FormField label={tr("리전")} errorText={form.region?errors.region:""}><Input ariaLabel={tr("추가할 대상의 리전")} value={form.region} onChange={({detail})=>change({...form,region:detail.value.trim()})}/></FormField>
      </ColumnLayout>
      {engine&&<Box color="text-body-secondary">{trx("기본 지표: {0}", [engine.metrics.map(m=>`${m.label} (${m.id})`).join(" · ")])}</Box>}
      {!data.enabled&&<Checkbox checked={form.enable} onChange={({detail})=>change({...form,enable:detail.checked})}>{tr("추가와 함께 자동 분석 켜기")}</Checkbox>}
      <Box><Button onClick={()=>{if(beforeSwitch()){setAdding(false);setForm(blank);setPending("");}}}>{tr("추가 취소")}</Button></Box>
    </SpaceBetween>}
  </SpaceBetween></Container>;
}

export default function AiThresholds({data, disabled, onDraft, beforeSwitch, hasDraft}) {
  const [targetKey,setTargetKey]=useState(data.targets[0]?.key||"");
  const [metricKey,setMetricKey]=useState(data.targets[0]?.metrics[0]?.key||"");
  const [values,setValues]=useState({});
  const target=data.targets.find(t=>t.key===targetKey);
  const metric=target?.metrics.find(m=>m.key===metricKey);
  useEffect(()=>{setTargetKey(data.targets[0]?.key||"");setMetricKey(data.targets[0]?.metrics[0]?.key||"");setValues({});},[data]);
  const targetOptions=data.targets.map(t=>({value:t.key,label:t.server_id}));
  const metricOptions=(target?.metrics||[]).map(m=>({value:m.key,label:m.id}));
  function problem(field,value) {
    if(!numeric(value))return tr("유한한 숫자를 입력하세요. 빈 값은 저장할 수 없습니다.");
    if(Number(value)<0 || (field.positive && Number(value)===0))return field.positive?tr("0보다 큰 값을 입력하세요."):tr("0 이상의 값을 입력하세요.");
    return "";
  }
  function update(field,value) {
    const next={...values,[field.key]:value};setValues(next);
    const changed=(metric?.fields||[]).filter(f=>f.editable && f.key in next && (!numeric(next[f.key]) || Number(next[f.key])!==f.value));
    if(!changed.length){onDraft(null);return;}
    const invalid=changed.some(f=>problem(f,next[f.key]));
    onDraft({section:"ai_thresholds",invalid,payload:{source_hash:data.source_hash,values:Object.fromEntries(changed.map(f=>[f.key,numeric(next[f.key])?Number(next[f.key]):next[f.key]]))}});
  }
  return <SpaceBetween size="l">
    <SpaceBetween direction="horizontal" size="m"><Badge color={data.enabled?"blue":"grey"}>{data.enabled?tr("파일 설정: 자동 분석 사용"):tr("파일 설정: 자동 분석 중지")}</Badge><Box color="text-body-secondary">{tr("저장한 설정은 트리거 관리자가 감지해 반영합니다. 실제 실행 여부는 아래 실행 상태에서 확인하세요.")}</Box></SpaceBetween>
    <Runtime initial={data.runtime}/>
    <Targets data={data} disabled={disabled} onDraft={onDraft} beforeSwitch={beforeSwitch} hasDraft={hasDraft}/>
    {!data.targets.length?null:<>
      <Container header={<Header variant="h2">{tr("대상별 호출 조건")}</Header>}><ColumnLayout columns={2}>
        <FormField label={tr("AI 분석 대상 DB")}><Select ariaLabel={tr("AI 분석 대상 DB")} options={targetOptions} selectedOption={targetOptions.find(t=>t.value===targetKey)||null} onChange={({detail})=>{if(beforeSwitch()){setTargetKey(detail.selectedOption.value);setMetricKey(data.targets.find(t=>t.key===detail.selectedOption.value)?.metrics[0]?.key||"");setValues({});}}}/></FormField>
        <FormField label={tr("판정 지표")}><Select ariaLabel={tr("AI 판정 지표")} options={metricOptions} selectedOption={metricOptions.find(m=>m.value===metricKey)||null} onChange={({detail})=>{if(beforeSwitch()){setMetricKey(detail.selectedOption.value);setValues({});}}}/></FormField>
      </ColumnLayout></Container>
      {metric&&<Container header={<Header variant="h2" description={tr("현재 파일에 선언된 항목만 수정합니다. 임계치를 낮추거나 대기시간을 줄이면 AI 호출 비용이 증가할 수 있습니다.")} actions={<Button disabled={!Object.keys(values).length} onClick={()=>{if(beforeSwitch())setValues({});}}>{tr("입력 취소")}</Button>}>{trx("{0} 임계치", [metric.id])}</Header>}><SpaceBetween size="l">
        <Alert type="info">{tr("절대값의 단위는 아래 조회식의 결과 단위입니다. 지표 이름만으로 퍼센트·개수·초당 건수를 확정하지 않습니다. 증가율·감소율만 %이고 대기시간은 초입니다.")}</Alert>
        <ColumnLayout columns={3}>{metric.fields.map(field=><FormField key={field.key} label={field.label} description={field.description} constraintText={field.editable?tr("{0} · {1} · 소수 입력 가능", [field.positive?tr("0 초과"):tr("0 이상"), field.unit]):field.noneditable_reason} errorText={field.key in values?problem(field,values[field.key]):undefined}>
          {field.declared?<Input ariaLabel={field.label} type="number" value={field.key in values?values[field.key]:String(field.value??"")} disabled={disabled||!field.editable} onChange={({detail})=>update(field,detail.value)}/>:<Box color="text-body-secondary">{tr("미선언")}</Box>}
        </FormField>)}</ColumnLayout>
        <Box>{trx("비교 기준: {0} · 최대 데이터 나이: {1}초", [metric.comparison==="previous_1m_average"?tr("직전 1분 평균"):metric.comparison==="previous_sample"?tr("직전 샘플"):metric.comparison, metric.max_age_seconds??tr("미확인")])}</Box>
        <ExpandableSection headerText={tr("실제 조회식 및 설정 경로")}><SpaceBetween size="s"><Box variant="code">{data.source}</Box><Box>{tr("지표 조회식 (읽기 전용)")}</Box><pre className="settings-diff">{metric.query||tr("미선언")}</pre><Box>{tr("원본 시각 조회식 (읽기 전용)")}</Box><pre className="settings-diff">{metric.timestamp_query||tr("미선언")}</pre></SpaceBetween></ExpandableSection>
      </SpaceBetween></Container>}
    </>}
  </SpaceBetween>;
}
