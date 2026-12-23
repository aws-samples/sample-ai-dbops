import { useCallback, useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import Pagination from "@cloudscape-design/components/pagination";
import TextFilter from "@cloudscape-design/components/text-filter";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";
import { api } from "../api.js";
import { fmtRecordedTime } from "../format.js";
import ChangeReview, { liveLabel, statusLabel } from "./ChangeReview.jsx";
import ActivityPolicies from "./ActivityPolicies.jsx";
import DailyReporting from "./DailyReporting.jsx";
import TargetManagement from "./TargetManagement.jsx";
import AiThresholds from "./AiThresholds.jsx";
import ScriptRegistration from "./ScriptRegistration.jsx";
import RedisScriptRegistration from "./RedisScriptRegistration.jsx";
import { t as tr, getLang } from "../i18n.js";
import { tx as trx } from "../i18n-jsx.js";
const ENGINES={mysql:"MySQL / Aurora MySQL",postgresql:"PostgreSQL / Aurora PostgreSQL",sqlserver:"SQL Server",oracle:"Oracle",redis:"Valkey / Redis",dynamodb:"DynamoDB"};
const TIERS={realtime:tr("초 단위"),standard:tr("분 단위"),deep:tr("시간 단위")};
// 범위 표기: 한국어는 "1~60", 영어는 "1–60"
const RANGE=getLang()==="en"?"–":"~";
const TIER_UNITS={realtime:tr("초"),standard:tr("분"),deep:tr("시간")};
const TITLES={"daily-reporting":tr("일일 설정 · 스키마 수집"),sns:tr("SNS 알림"),"ai-thresholds":tr("AI 분석 임계치"),targets:tr("감시 대상 등록"),monitoring:tr("DB 엔진별 모니터링"),scope:tr("계정 · 리전"),schedules:tr("수집 주기"),assignments:tr("수집 스크립트"),policies:tr("액션별 정책")};
const DESCRIPTIONS={"daily-reporting":tr("실제 적용 파라미터는 서버별, 스키마는 복제 그룹·DB별 현재 Primary에서 수집합니다."),sns:tr("수신 그룹의 이메일과 SNS 토픽, 일일 변경 보고 대상을 지정합니다."),"ai-thresholds":tr("메트릭 기반 Bedrock 자동 분석의 기존 호출 조건을 대상 DB·지표별로 조정합니다."),targets:tr("전체 감시 대상 목록을 확인하고 셀프 매니지드 DB를 등록·변경하거나 감시 대상에서 제외합니다."),monitoring:tr("수집할 DB 엔진과 제외 대상을 지정합니다. 제외해도 서비스 DB 자체는 변경하지 않습니다."),scope:tr("계정별로 수집 리전과 교차 계정 역할을 지정합니다. 자격증명 원문은 저장하지 않습니다."),schedules:tr("엔진별 조회 주기와 일일 수집 시각을 관리합니다. 실제 지원 범위와 적용 조건을 함께 확인하세요."),assignments:tr("커스텀 수집 스크립트를 추가하고 수집 여부와 초·분·시간 배치를 지정합니다."),policies:tr("엔진별 전체 진단·조치 항목을 각각 설정합니다. 기본은 상세 보고만 하며 사용자가 수동으로 조치합니다.")};
function choice(value,options){return options.find(x=>x.value===value)||{value,label:value};}
function Notes({items=[]}){return <SpaceBetween size="xs">{items.filter(Boolean).map((x,i)=><Box key={i} color="text-body-secondary">{x}</Box>)}</SpaceBetween>;}
function EngineSelect({value,onChange,engines,disabled=false}){const options=(engines||Object.keys(ENGINES)).map(e=>({value:e,label:ENGINES[e]||e}));return <FormField label={tr("DB 엔진")}><Select ariaLabel={tr("DB 엔진 선택")} disabled={disabled} selectedOption={choice(value,options)} options={options} onChange={({detail})=>onChange(detail.selectedOption.value)}/></FormField>;}

export default function Settings({section,session,config}){
  const [result,setResult]=useState(null);const [error,setError]=useState("");const [loading,setLoading]=useState(true);
  const [draft,setDraft]=useState(null);const [reason,setReason]=useState("");const [busy,setBusy]=useState(false);const [change,setChange]=useState(null);const [changes,setChanges]=useState([]);
  // 기본 배포 전의 릴리스 기본값은 조회만 한다. 바인딩된 작업공간은 역할에 따라 편집한다.
  const installation=config?.managed_source?.bound;
  const waiting=installation===false&&["monitoring","scope","schedules","assignments","targets"].includes(section);
  const editable=["admin","editor"].includes(session.user.role)&&!waiting;
  const [networkBusy,setNetworkBusy]=useState(false);
  const [registrationCompleted,setRegistrationCompleted]=useState(0);
  const [activityCompleted,setActivityCompleted]=useState(0);
  const [dailyCompleted,setDailyCompleted]=useState(0);
  const [networkReport,setNetworkReport]=useState(null);
  const [networkError,setNetworkError]=useState("");
  useEffect(()=>{setNetworkReport(null);setNetworkError("");},[section,result?.revision]);
  const load=useCallback(async()=>{
    setLoading(true);setError("");setResult(null);
    try{const data=await api(["daily-reporting","sns"].includes(section)?"/api/daily-reporting":section==="ai-thresholds"?"/api/ai-thresholds":section==="targets"?"/api/target-inventory":section==="policies"?"/api/activity-policies":"/api/environment");setResult(data);setNetworkReport(null);setNetworkError("");const history=await api("/api/settings-changes");setChanges(history.items);setDraft(null);}
    catch(e){setError(e.message);}finally{setLoading(false);}
  },[section]);
  useEffect(()=>{load();},[load]);
  useEffect(()=>{const guard=e=>{if(draft){e.preventDefault();e.returnValue="";}};const navigate=e=>{if(draft&&!window.confirm(tr("저장하지 않은 입력이 있습니다. 변경안을 만들지 않고 이동할까요?")))e.preventDefault();};window.addEventListener("beforeunload",guard);window.addEventListener("console-before-navigation",navigate);return()=>{window.removeEventListener("beforeunload",guard);window.removeEventListener("console-before-navigation",navigate);};},[draft]);
  function beforeSwitch(){if(busy||networkBusy)return false;if(draft&&!window.confirm(tr("저장하지 않은 입력을 버리고 선택을 바꿀까요?")))return false;setDraft(null);setReason("");return true;}
  async function create(){
    if(!draft||draft.pending||draft.invalid)return;setBusy(true);setError("");
    try{const r=await api("/api/changes",{method:"POST",body:JSON.stringify({section:draft.section||"environment",payload:draft.payload,base_revision:result.revision,reason})});setChange(r.change);if(draft.section==="script_registration")setRegistrationCompleted(n=>n+1);if(draft.section==="activity_policies")setActivityCompleted(n=>n+1);if(draft.section==="daily_reporting")setDailyCompleted(n=>n+1);setDraft(null);setReason("");const h=await api("/api/settings-changes");setChanges(h.items);}
    catch(e){setError(e.message);}finally{setBusy(false);}
  }
  async function refreshTargets(){
    if(!beforeSwitch())return;setBusy(true);setError("");
    try{const data=await api("/api/target-inventory/refresh",{method:"POST",body:JSON.stringify({reason:tr("사용자 요청으로 전체 감시 대상 운영 관측 새로고침")})});setResult(section==="monitoring"?await api("/api/environment"):data);}
    catch(e){setError(e.message);}finally{setBusy(false);}
  }
  async function networkCheck(targetKey,checkReason){
    if(!result || !config?.network_check_enabled || session.user.role!=="admin" || networkBusy || busy || draft)return;
    setNetworkBusy(true);setNetworkError("");setNetworkReport(null);
    try{
      const report=await api("/api/network-check",{method:"POST",body:JSON.stringify({target_key:targetKey,base_revision:result.revision,reason:checkReason})});
      setNetworkReport(report);
    }catch(e){setNetworkError(e.message);}finally{setNetworkBusy(false);}
  }
  async function updated(c){setChange(c);await load();}
  async function reopen(id){try{setChange((await api(`/api/changes/${id}`)).change);}catch(e){setError(e.message);}}
  return <ContentLayout header={<Header variant="h1" description={DESCRIPTIONS[section]} actions={<SpaceBetween direction="horizontal" size="xs"><Button iconName="refresh" disabled={!!draft||busy||networkBusy} onClick={load}>{section==="targets"?tr("등록 목록 새로고침"):tr("새로고침")}</Button>{["targets","monitoring"].includes(section)&&<Button disabled={!!draft||busy||networkBusy||!config?.target_observation_enabled||!["editor","approver","admin"].includes(session.user.role)} loading={busy} onClick={refreshTargets}>{tr("운영 수집 상태 조회")}</Button>}</SpaceBetween>}>{TITLES[section]}</Header>}>
    <SpaceBetween size="l">
      <Alert type="info" header={tr("실제 구성 관리 · 저장과 운영 반영은 별도")}>{trx("변경안 작성 → 내용 검토 → 승인 → 구성 저장 순서로 처리합니다. 현재 운영 조회 {0}, 운영 쓰기 {1}. 샘플 설정으로 대체하지 않습니다.", [config?.live_enabled?tr("활성"):tr("비활성"), config?.live_writes_enabled?tr("활성"):tr("비활성")])}</Alert>
      {error&&<Alert type="error">{error}</Alert>}
      {waiting&&<Alert type="warning" header={tr("기본 배포 후에 변경할 수 있습니다")}>{tr("설치 마법사의 기본 배포가 아직 없습니다. 아래 값은 릴리스 기본값이며 저장할 수 없습니다. [설치 · 배포] > 기본 배포 마법사를 마치면 그 배포의 구성이 여기에 표시됩니다.")}</Alert>}
      {loading?<Box padding="l"><Spinner size="large"/></Box>:result&&<>
        <SpaceBetween direction="horizontal" size="m"><Badge color="blue">{trx("구성 버전 {0}", [result.revision])}</Badge><Box color="text-body-secondary">{trx("권한: {0}{1}", [session.user.role, !editable?tr(" · 조회 전용 또는 승인 전용"):""])}</Box></SpaceBetween>
        {section==="targets"&&<TargetManagement data={result.data} disabled={!editable||networkBusy} onDraft={setDraft} beforeSwitch={beforeSwitch} onNetworkCheck={networkCheck} networkEnabled={!!config?.network_check_enabled && session.user.role==="admin" && !draft && !busy} networkBusy={networkBusy} networkReport={networkReport} networkError={networkError}/>}
        {section==="ai-thresholds"&&<AiThresholds data={result.data} disabled={!editable} onDraft={setDraft} beforeSwitch={beforeSwitch} hasDraft={!!draft}/>}
        {section==="monitoring"&&<Monitoring data={result.data.monitoring} disabled={!editable} onDraft={setDraft} beforeSwitch={beforeSwitch}/>}
        {section==="scope"&&<Scope data={result.data.scope} disabled={!editable} onDraft={setDraft} beforeSwitch={beforeSwitch}/>}
        {section==="schedules"&&<Schedules data={result.data.schedules||{}} disabled={!editable} onDraft={setDraft} beforeSwitch={beforeSwitch}/>}
        {section==="assignments"&&<Assignments data={result.data.assignments?.scripts||result.data.assignments||{}} registrationCompleted={registrationCompleted} saving={busy} disabled={!editable||busy} onDraft={setDraft} beforeSwitch={beforeSwitch}/>}
        {["daily-reporting","sns"].includes(section)&&<DailyReporting data={result.data} kind={section==="sns"?"recipients":"collection"} completed={dailyCompleted} disabled={!editable||busy} onDraft={setDraft}/>}
        {section==="policies"&&<ActivityPolicies data={result.data} completed={activityCompleted} disabled={!editable||busy} saving={busy} onDraft={setDraft} beforeSwitch={beforeSwitch}/>}
        <Notes items={result.data?.section_notes?.[section]??result.data?.notes}/>
      </>}
      {draft?.pending&&<Alert type="info">{tr("등록 폼에서 ‘등록 내용으로 변경안 준비’를 누른 뒤 사유를 입력하세요.")}</Alert>}
      {draft&&!draft.pending&&<Container header={<Header variant="h2">{tr("변경안 작성")}</Header>}><SpaceBetween size="m"><Alert type="warning">{tr("입력한 값은 아직 저장되지 않았습니다. 다른 메뉴로 이동하기 전에 변경안을 생성하세요.")}</Alert><FormField label={tr("변경 사유")} constraintText={tr("3~1000자. 비밀번호나 액세스 키를 입력하지 마세요.")}><Textarea ariaLabel={tr("변경 사유")} value={reason} rows={2} onChange={({detail})=>setReason(detail.value)}/></FormField><Button variant="primary" loading={busy} disabled={!editable||networkBusy||draft.pending||draft.invalid||reason.trim().length<3||reason.length>1000} onClick={create}>{tr("변경안 생성")}</Button></SpaceBetween></Container>}
      {change&&<ChangeReview key={change.id} change={change} session={session} onUpdated={updated} config={config} disabled={!!draft||networkBusy}/>}
      <ExpandableSection headerText={tr("구성 변경 이력 ({0})", [changes.length])}>
        <Table trackBy="id" items={changes} columnDefinitions={[{id:"status",header:tr("상태"),cell:r=>statusLabel(r.status)},{id:"reason",header:tr("사유"),cell:r=><Button variant="link" onClick={()=>reopen(r.id)}>{r.reason}</Button>},{id:"author",header:tr("작성자"),cell:r=>r.created_by},{id:"at",header:tr("작성 시각"),cell:r=>fmtRecordedTime(r.created_at)},{id:"live",header:tr("운영 반영"),cell:r=>liveLabel(r.live_status)}]} empty={<Box>{tr("기록된 변경안이 없습니다.")}</Box>}/>
      </ExpandableSection>
    </SpaceBetween>
  </ContentLayout>;
}

function Monitoring({data,disabled,onDraft}){
  const [rows,setRows]=useState(data.engines||[]);const [excluded,setExcluded]=useState((data.excluded_identifiers?.items||[]).join("\n"));
  useEffect(()=>{setRows(data.engines||[]);setExcluded((data.excluded_identifiers?.items||[]).join("\n"));},[data]);
  function emit(next=rows,text=excluded,engineChanged=true,confirmOff=[],confirmOn=[]){onDraft({payload:{kind:"monitoring",...(engineChanged?{engines:next.filter(r=>r.enabled&&r.supported!==false).map(r=>r.engine),...(confirmOff.length||confirmOn.length?{confirm_off:confirmOff,confirm_on:confirmOn}:{})}:{}),excluded_identifiers:text.split(/\n/).map(x=>x.trim()).filter(Boolean)}});}
  const scoped=rows.some(r=>r.setting_scope==="discovery_and_scrape");
  const count=value=>value==null?tr("미확인"):value;
  const observed={up:["success",tr("수집 관측 확인")],down:["error",tr("수집/연결 실패")],excluded:["pending",tr("제외 설정됨 · 반영 미검증")],unknown:["pending",tr("관측 미확인")]};
  return <SpaceBetween size="l">
    <Alert type="info" header={tr("자동 발견 설정과 실제 수집 상태는 별개입니다")}>{trx("체크박스는 엔진별 구성 설정이며 실제 관측과 별개입니다. {0} Oracle에 편집 가능한 토글이 있으면 수동/정적 수집 경로에만 적용됩니다. 등록만으로 정상이라고 표시하지 않으며 관측 없음·오래된 관측은 미확인입니다. 위 ‘운영 수집 상태 조회’를 눌러 관측을 갱신하세요. Redis/Valkey는 up와 redis_up를 함께 확인합니다.", [scoped?tr("이 작업공간의 엔진 선택은 자동 발견과 수동/정적 스크레이프 경로를 함께 제어합니다. 엔진 수집 OFF/재포함은 운영 반영 한 번에 자동 발견 게시와 스크레이프 게시를 차례로 실행합니다(제외 식별자·계정 범위 변경은 자동 발견 게시만). 실제 관측은 별도로 확인하세요."):tr("자동 발견 엔진 선택은 기존 수동/정적 대상을 중단하지 않습니다.")])}</Alert>
    {scoped&&<Alert type="warning">{tr("엔진 선택을 처음 변경하면 직접 OFF로 바꾼 엔진만 새 OFF로 기록하고 설치기의 다른 OFF 기본값은 보존합니다. 운영 반영 때 이어지는 scrape 게시는 저장 후 비활성 엔진 전체(이전 설정 OFF 포함)의 기존 관리 job을 제외하며, 그 범위는 변경 검토 화면에 표시됩니다. 정확한 관리 job 목록·건수는 live CM 게시 결과에서만 확인할 수 있으며 저장 전 미리보기가 불가능합니다. 이전 설정 OFF는 다음 엔진 저장 시 확인 메타로 이행하고, 그 전 구 overlay 게시에는 기존 drop이 남을 수 있습니다.")}</Alert>}
    {data.auto_discovery_enabled===false&&<Alert type="warning">{tr("자동 발견 전체 설정이 꺼져 있습니다. 아래 엔진 선택만으로 자동 발견이 실행되지는 않습니다.")}</Alert>}
    {data.scope_effect?.reason&&<Alert type="warning" header={tr("현재 설정의 적용 범위")}>{data.scope_effect.reason}</Alert>}<Table wrapLines items={rows} trackBy="engine" header={<Header variant="h2" counter={`(${rows.length})`}>{tr("모니터링 대상 엔진")}</Header>} columnDefinitions={[
    {id:"engine",header:tr("DB 엔진"),width:220,minWidth:180,cell:r=><Box variant="strong">{ENGINES[r.engine]||r.engine}</Box>},
    {id:"enabled",header:tr("자동 발견 / 수집 경로 설정"),width:180,minWidth:170,cell:r=>r.supported===false?<Box>{r.engine==="oracle"||r.manual_supported?tr("수동/정적 등록 전용"):tr("이 경로 미지원")}</Box>:<><Checkbox checked={r.enabled} disabled={disabled||data.supported===false} onChange={({detail})=>{const n=rows.map(x=>x.engine===r.engine?{...x,enabled:detail.checked}:x);const off=n.filter(x=>x.supported!==false&&x.enabled===false&&data.engines.some(y=>y.engine===x.engine&&y.enabled===true)).map(x=>x.engine);const on=n.filter(x=>x.supported!==false&&x.enabled===true&&data.engines.some(y=>y.engine===x.engine&&y.enabled===false&&(y.explicit_off||y.legacy_off))).map(x=>x.engine);if(scoped&&(off.length||on.length)&&!window.confirm(tr("엔진 수집 {0}{1}{2}를 확인하시겠습니까? 운영 반영 때 자동 발견 게시에 이어 scrape 게시로 기존 관리 job을 제외 또는 재포함합니다. 정확한 job 목록·건수는 게시 후 변경 결과에 표시합니다.", [off.length?tr("중단 ")+off.join(", "):"", off.length&&on.length?" / ":"", on.length?tr("재개 ")+on.join(", "):""])))return;setRows(n);emit(n,excluded,true,scoped?off:[],scoped?on:[]);}}>{r.engine==="oracle"?(r.enabled?tr("수동/정적 수집 선택됨"):(r.explicit_off||r.legacy_off||data.engines.some(y=>y.engine===r.engine&&y.enabled===true))?tr("수동/정적 수집 중단 선택됨"):tr("수동/정적 수집 선택 안 함 · 등록된 job 수집은 유지")):r.setting_scope==="discovery_and_scrape"?(r.enabled?tr("엔진 수집 선택됨"):(r.explicit_off||r.legacy_off||data.engines.some(y=>y.engine===r.engine&&y.enabled===true))?tr("엔진 수집 중단 선택됨"):tr("자동 발견 선택 안 함 · 등록된 job 수집은 유지")):(r.enabled?tr("자동 발견 선택됨"):tr("자동 발견 선택 안 함"))}</Checkbox>{r.legacy_off&&!r.enabled&&<Box>{tr("OFF(이전 설정)")}</Box>}</>},
    {id:"registered",header:tr("등록된 대상"),width:190,minWidth:160,cell:r=><>{trx("수동 {0} · 정적 {1}", [count(r.registered_counts?.manual), count(r.registered_counts?.static)])}<div>{trx("일일 선언 {0} (실시간 관측과 별개)", [count(r.registered_counts?.daily)])}</div></>},
    {id:"observed",header:tr("실제 수집 관측"),width:260,minWidth:220,cell:r=>{const state=observed[r.observed_status]||observed.unknown;return <><StatusIndicator type={state[0]}>{state[1]}</StatusIndicator><div>{trx("확인 {0} · 실패 {1} · 미확인 {2} · 제외 설정 {3} (게시·중단 미검증)", [count(r.observed_counts?.up), count(r.observed_counts?.down), count(r.observed_counts?.unknown), count(r.excluded_count)])}</div><div>{fmtRecordedTime(r.observed_at,tr("관측 시각 없음"))}</div><div>{r.observed_reason||tr("운영 관측을 아직 확인하지 않았습니다.")}</div></>;}},
    {id:"reason",header:tr("수집 범위 / 제약"),cell:r=><div className="settings-scope-note">{r.registration_note||r.reason||r.note||(r.setting_scope==="discovery_and_scrape"?tr("자동 발견과 수동/정적 스크레이프 설정에 적용"):tr("현재 설정의 자동 발견 경로에 적용"))}</div>},
  ]} empty={<Box>{tr("엔진 설정을 확인할 수 없습니다.")}</Box>}/>
  {data.supported===false&&<Alert type="warning">{data.reason}</Alert>}
  <Container header={<Header variant="h2">{tr("개별 서버 제외")}</Header>}><FormField label={tr("제외할 DB 식별자")} description={tr("한 줄에 하나씩 입력합니다. 설정에 명시한 식별자만 제외합니다.")}><Textarea disabled={disabled||data.excluded_identifiers?.supported===false} value={excluded} onChange={({detail})=>{setExcluded(detail.value);emit(rows,detail.value,false);}} rows={3}/></FormField><Notes items={[data.excluded_identifiers?.reason,data.source]}/></Container></SpaceBetween>;
}

function Scope({data,disabled,onDraft}){
  const [rows,setRows]=useState((data.accounts||[]).map((r,i)=>({...r,_key:i+1,_regions:r.regions.join(", ")})));
  useEffect(()=>setRows((data.accounts||[]).map((r,i)=>({...r,_key:i+1,_regions:r.regions.join(", ")}))),[data]);
  function update(next){setRows(next);onDraft({payload:{kind:"scope",accounts:next.map(({account_id,name,role_arn,_regions})=>({account_id,name,role_arn,regions:_regions.split(/[,\s]+/).filter(Boolean)}))}});}
  const blocked=disabled||data.supported===false;
  return <SpaceBetween size="l">{data.supported===false&&<Alert type="warning">{data.reason}</Alert>}
    <Notes items={[data.hub,data.isolation,...(data.limits||[]),data.applies_when]}/>
    <Alert type="info">{tr("대상 계정의 IAM 신뢰 관계와 네트워크 연결은 별도로 준비되어야 합니다. 계정 삭제는 수집 대상 목록에서만 제외하며 AWS 계정을 삭제하지 않습니다.")}</Alert>
    {rows.map((row,index)=><Container key={row._key} header={<Header variant="h2" actions={<Button disabled={blocked} onClick={()=>update(rows.filter(x=>x._key!==row._key))}>{tr("수집 대상에서 제외")}</Button>}>{trx("계정 {0}{1}", [index+1, row.name?` · ${row.name}`:""])}</Header>}><ColumnLayout columns={2}><FormField label={tr("AWS 계정 ID")} constraintText={tr("12자리 숫자")}><Input ariaLabel={tr("AWS 계정 ID")} disabled={blocked} value={row.account_id} onChange={({detail})=>update(rows.map(x=>x._key===row._key?{...x,account_id:detail.value}:x))}/></FormField><FormField label={tr("계정 설명")}><Input ariaLabel={tr("계정 설명")} disabled={blocked} value={row.name||""} onChange={({detail})=>update(rows.map(x=>x._key===row._key?{...x,name:detail.value}:x))}/></FormField><FormField label={tr("수집 리전")} constraintText={tr("쉼표로 구분. 예: ap-northeast-2, us-east-1")}><Input ariaLabel={tr("수집 리전")} disabled={blocked} value={row._regions} onChange={({detail})=>update(rows.map(x=>x._key===row._key?{...x,_regions:detail.value}:x))}/></FormField><FormField label={tr("교차 계정 역할 ARN")} constraintText={tr("대상 계정 ID와 일치하는 IAM 역할. 허브 계정의 기존 자격증명 사용 시 빈 값 허용.")}><Input ariaLabel={tr("교차 계정 역할 ARN")} disabled={blocked} value={row.role_arn||""} onChange={({detail})=>update(rows.map(x=>x._key===row._key?{...x,role_arn:detail.value}:x))}/></FormField></ColumnLayout></Container>)}
    {!rows.length&&<Box>{tr("저장된 수집 계정이 없습니다. 계정을 추가하고 리전을 지정하세요.")}</Box>}
    <Button iconName="add-plus" disabled={blocked} onClick={()=>update([...rows,{_key:Math.max(0,...rows.map(x=>x._key))+1,account_id:"",name:"",role_arn:"",_regions:""}])}>{tr("수집 계정 추가")}</Button><Notes items={[data.empty_means,data.source]}/>
  </SpaceBetween>;
}

function Schedules({data,disabled,onDraft,beforeSwitch}){
  const [selected,setSelected]=useState("all");const [tierValues,setTierValues]=useState({});const [daily,setDaily]=useState(data.daily||{});const [dirtyKind,setDirtyKind]=useState(null);
  const engineRows=data.engines||data.per_engine?.items||[];
  const options=[{value:"all",label:tr("전체 공통 기본값")},...engineRows.map(x=>({value:x.engine,label:ENGINES[x.engine]||x.engine}))];
  const engineRow=engineRows.find(x=>x.engine===selected);
  const storedTiers=()=>Object.fromEntries(Object.entries(engineRow?.tiers||data.tiers||{}).map(([k,v])=>[k,(selected!=="all"&&v.inherited)?"":String(v.value??v)]));
  const storedDaily=()=>{const d=engineRow?.daily||data.daily||{};return {...d,...(selected!=="all"?{time:d.inherited?.time?"":d.time,timezone:d.inherited?.timezone?"":d.timezone}:{})};};
  function reset(){setTierValues(storedTiers());setDaily(storedDaily());setDirtyKind(null);}
  function tierError(tier,raw){
    const spec=data.tiers?.[tier];const value=String(raw??"").trim();
    if(!spec)return "";
    if(value==="")return selected==="all"?tr("값을 입력하세요."):"";
    if(!/^\d+$/.test(value))return tr("정수만 입력할 수 있습니다.");
    const number=Number(value);
    if(number<spec.min||number>spec.max)return tr("{0}~{1} 범위에서 입력하세요.", [spec.min, spec.max]);
    if(selected!=="all"&&selected!=="redis"&&tier==="realtime"&&number<spec.value)return tr("공통 초 단위 주기({0})보다 짧게 설정할 수 없습니다.", [spec.value]);
    return "";
  }
  function dailyError(field,raw){
    const value=String(raw??"").trim();
    if(value==="")return selected==="all"?tr("값을 입력하세요."):"";
    if(field==="time"&&!/^([01]\d|2[0-3]):[0-5]\d$/.test(value))return tr("00:00~23:59 형식(HH:MM)으로 입력하세요.");
    return "";
  }
  useEffect(reset,[data,selected]);
  const blocked=disabled||(selected!=="all"&&engineRow?.supported===false);
  function emitTiers(values){
    setTierValues(values);const stored=storedTiers();
    if(Object.keys(TIERS).every(k=>String(values[k]??"").trim()===String(stored[k]??""))){setDirtyKind(null);onDraft(null);return;}
    setDirtyKind("tiers");
    onDraft({invalid:Object.keys(TIERS).some(k=>tierError(k,values[k])),payload:{kind:"schedules",...(selected!=="all"?{engine:selected}:{}),tiers:Object.fromEntries(Object.entries(values).filter(([k])=>engineRow?.tiers?.[k]?.supported!==false).map(([k,v])=>[k,v===""&&selected!=="all"?null:/^\d+$/.test(v)?Number(v):v]))}});
  }
  function emitDaily(d){
    setDaily(d);const stored=storedDaily();
    if(!!d.enabled===!!stored.enabled&&String(d.time??"").trim()===String(stored.time??"")&&String(d.timezone??"").trim()===String(stored.timezone??"")){setDirtyKind(null);onDraft(null);return;}
    setDirtyKind("daily");
    onDraft({invalid:!!(dailyError("time",d.time)||dailyError("timezone",d.timezone)),payload:{kind:"schedules",...(selected!=="all"?{engine:selected}:{}),daily:selected==="all"?{enabled:d.enabled,time:d.time,timezone:d.timezone}:{time:d.time||null,timezone:d.timezone||null}}});
  }
  const dailyBlocked=disabled||daily.supported===false;
  return <SpaceBetween size="l"><Container header={<Header variant="h2">{tr("수집 주기")}</Header>}><SpaceBetween size="l"><FormField label={tr("적용 엔진")}><Select ariaLabel={tr("적용 엔진 선택")} options={options} selectedOption={choice(selected,options)} onChange={({detail})=>{if(beforeSwitch())setSelected(detail.selectedOption.value);}}/></FormField>
    {engineRow?.reason&&<Alert type="info">{engineRow.reason}</Alert>}
    <ColumnLayout columns={3}>{Object.entries(TIERS).map(([tier,label])=><FormField key={tier} label={label} errorText={dirtyKind==="tiers"?tierError(tier,tierValues[tier]):""} constraintText={engineRow?.tiers?.[tier]?.reason||`${selected!=="all"&&selected!=="redis"&&tier==="realtime"?data.tiers?.[tier]?.value:data.tiers?.[tier]?.min}${RANGE}${data.tiers?.[tier]?.max} ${TIER_UNITS[tier]}`}><Input ariaLabel={label+tr(" 수집 주기")} placeholder={selected==="redis"?tr("배포된 scrape 기본값"):selected!=="all"?tr("공통값 상속 ({0})", [data.tiers?.[tier]?.value]):""} type="number" disabled={blocked||engineRow?.tiers?.[tier]?.supported===false||dirtyKind==="daily"} value={tierValues[tier]||""} onChange={({detail})=>emitTiers({...tierValues,[tier]:detail.value})}/></FormField>)}</ColumnLayout>
    {selected!=="all"&&<Box color="text-body-secondary">{selected==="redis"?tr("빈 값은 배포된 scrape 기본값입니다. 초 단위가 INFO + Lua 전 항목의 실제 수집 주기이며 매 수집으로 고정됩니다."):tr("빈 값은 공통 주기를 상속합니다. 값을 입력한 주기만 이 엔진에 별도로 적용합니다.")}</Box>}
    <Notes items={data.collection?.notes}/>
    <Table items={selected==="all"?(data.collection?.engines||[]):(data.collection?.engines||[]).filter(row=>row.engine===selected)} trackBy="engine" header={<Header variant="h3" description={tr("소스 설정 기준 명목값입니다. 배포·실측 값이 아니며 SQL 실행(캐시)과 표본 저장(scrape)은 다릅니다.")}>{tr("엔진별 수집 주기 근거")}</Header>} columnDefinitions={[
      {id:"engine",header:tr("엔진 / 수집 방식"),cell:r=><><Box variant="strong">{r.label}</Box><Box color="text-body-secondary">{r.cache_mechanism}</Box></>},
      {id:"scrape",header:tr("표본 저장(scrape)"),cell:r=>tr("소스 기본값 {0}초 · 배포 미확인", [r.scrape_seconds])},
      {id:"tiers",header:tr("SQL 실행(캐시) / 갱신 간격"),cell:r=><SpaceBetween size="xs">{Object.entries(TIERS).map(([tier,label])=>{const t=r.tiers?.[tier];if(!t)return null;return <Box key={tier}>
        {trx("{0}: 설정 {1}초{2} · {3}{4}", [label, t.setting_seconds, t.engine_override?tr(" (엔진별)"):"", t.nominal_seconds==null?tr("단일 갱신 주기 확인 불가 — {0}", [t.reason||tr("블록/지표별 상이")]):tr("명목 기대 갱신 {0}초 (대략 {1}~{2}초, 실측 아님)", [t.nominal_seconds, t.min_seconds, t.max_seconds]), t.source_block_cache?.values?.length?tr(" · 원본 블록별 캐시 {0}초", [t.source_block_cache.values.join("/")]):""])}
      </Box>;})}</SpaceBetween>},
    ]} empty={<Box>{tr("수집 주기 근거를 확인할 수 없습니다. 설정 주기만으로 실제 갱신을 추정하지 마세요.")}</Box>}/>
    <Notes items={data.notes}/>{data.per_engine?.supported===false&&<Alert type="warning">{data.per_engine.reason}</Alert>}
  </SpaceBetween></Container>
    <Container header={<Header variant="h2" description={tr("크기·개수 등 수치 메트릭용입니다. 파라미터·스키마 스냅샷은 별도 메뉴에서 설정합니다.")}>{tr("일일 수집 시각")}</Header>}><SpaceBetween size="m">
      <Checkbox checked={!!daily.enabled} disabled={dailyBlocked||selected!=="all"||dirtyKind==="tiers"||(!daily.ready&&!daily.enabled)} onChange={({detail})=>emitDaily({...daily,enabled:detail.checked})}>{tr("일일 수집 사용 (전체 공통)")}</Checkbox>
      {selected!=="all"&&<Box>{tr("사용 여부는 공통 설정을 따릅니다. 아래 빈 값은 공통 시각·시간대를 상속합니다.")}</Box>}
      <ColumnLayout columns={2}><FormField label={tr("수집 시각")} constraintText={tr("24시간 HH:MM")} errorText={dirtyKind==="daily"?dailyError("time",daily.time):""}><Input ariaLabel={tr("일일 수집 시각")} disabled={dailyBlocked||dirtyKind==="tiers"} placeholder={selected!=="all"?tr("공통값 상속 ({0})", [data.daily?.time]):""} value={daily.time||""} onChange={({detail})=>emitDaily({...daily,time:detail.value})}/></FormField><FormField label={tr("시간대")} constraintText={tr("IANA 시간대. 예: Asia/Seoul")} errorText={dirtyKind==="daily"?dailyError("timezone",daily.timezone):""}><Input ariaLabel={tr("일일 수집 시간대")} disabled={dailyBlocked||dirtyKind==="tiers"} placeholder={selected!=="all"?tr("공통값 상속 ({0})", [data.daily?.timezone]):""} value={daily.timezone||""} onChange={({detail})=>emitDaily({...daily,timezone:detail.value})}/></FormField></ColumnLayout>
      {daily.next_scheduled_utc&&<Box color="text-body-secondary">{trx("설정상 다음 실행 예정: {0}. 배포 및 실제 실행 확인은 별도입니다.", [fmtRecordedTime(daily.next_scheduled_utc)])}</Box>}
      <Notes items={[...(daily.blockers||[]),daily.reason]}/>
    </SpaceBetween></Container>
    {dirtyKind&&<Alert type="info" action={<Button onClick={()=>{if(beforeSwitch())reset();}}>{tr("입력 취소")}</Button>}>{tr("초·분·시간 주기와 일일 시각은 서로 다른 변경안으로 검토합니다. 현재 입력을 저장하거나 취소하면 다른 항목을 변경할 수 있습니다.")}</Alert>}
  </SpaceBetween>;
}

function Assignments({data,disabled,onDraft,beforeSwitch,registrationCompleted,saving}){
  const [engine,setEngine]=useState("mysql");const [items,setItems]=useState(data.items||[]);const [script,setScript]=useState(null);const [content,setContent]=useState("");const [error,setError]=useState("");const [page,setPage]=useState(1);const [filter,setFilter]=useState("");
  const [registration,setRegistration]=useState(null);const [adding,setAdding]=useState(false);
  useEffect(()=>{setRegistration(null);},[registrationCompleted]);
  useEffect(()=>{setItems(data.items||[]);setPage(1);setRegistration(null);setAdding(false);},[data]);
  const matching=items.filter(x=>x.engine===engine&&`${x.label} ${x.script_id} ${x.path}`.toLowerCase().includes(filter.toLowerCase()));
  const pages=Math.max(1,Math.ceil(matching.length/15));
  const options=Object.entries(TIERS).map(([value,label])=>({value,label}));
  function update(row,patch){if(script){if(!beforeSwitch())return;setScript(null);setContent("");}const next=items.map(x=>x.engine===row.engine&&x.script_id===row.script_id?{...x,...patch}:x);setItems(next);
    const stored=new Map((data.items||[]).map(x=>[`${x.engine}/${x.script_id}`,x]));
    if(next.every(x=>{const before=stored.get(`${x.engine}/${x.script_id}`);return before&&before.tier===x.tier&&!!before.enabled===!!x.enabled;})){onDraft(null);return;}
    onDraft({payload:{kind:"assignments",source_hash:data.source_hash,items:next.filter(x=>x.engine===engine&&x.supported!==false).map(({engine,script_id,tier,enabled})=>({engine,script_id,tier,enabled}))}});}
  async function edit(row){if(!beforeSwitch())return;setItems(data.items||[]);setError("");try{const response=await api("/api/scripts");const found=response.data.items.find(x=>x.path===row.path);if(!found)throw Error(tr("원본 스크립트를 찾을 수 없습니다."));setScript(found);setContent(found.content);}catch(e){setError(e.message);}}
  async function add(){if(!beforeSwitch())return;setAdding(true);setScript(null);setItems(data.items||[]);setError("");try{const response=await api(engine==="redis"?"/api/redis-script-registration":"/api/script-registration");setRegistration(response.data);onDraft({section:"script_registration",pending:true});}catch(e){setError(e.message);}finally{setAdding(false);}}
  function cancelAdd(){if(beforeSwitch())setRegistration(null);}
  const addSupported=engine==="redis"||data.engines?.find(e=>e.engine===engine)?.supported===true;
  return <SpaceBetween size="l"><EngineSelect value={engine} disabled={adding||saving} onChange={e=>{if(beforeSwitch()){setEngine(e);setScript(null);setRegistration(null);setItems(data.items||[]);setPage(1);setFilter("");}}}/>
    {registration&&(engine==="redis"?<RedisScriptRegistration key={engine} catalog={registration} disabled={disabled} onDraft={onDraft} onCancel={cancelAdd}/>:<ScriptRegistration key={engine} engine={engine} catalog={registration} disabled={disabled} onDraft={onDraft} onCancel={cancelAdd}/>)}
    {error&&<Alert type="error">{error}</Alert>}
    {data.engines?.find(e=>e.engine===engine)?.reason&&<Alert type="info">{data.engines.find(e=>e.engine===engine).reason}</Alert>}
    <Table trackBy="script_id" items={matching.slice((Math.min(page,pages)-1)*15,Math.min(page,pages)*15)} header={<Header variant="h2" counter={`(${matching.length})`} actions={<Button variant="primary" disabled={disabled||!addSupported||!!registration||adding} loading={adding} onClick={add}>{tr("신규 커스텀 스크립트 추가")}</Button>}>{tr("수집 스크립트 목록")}</Header>} filter={<TextFilter filteringText={filter} filteringPlaceholder={tr("스크립트 이름 또는 경로 검색")} filteringAriaLabel={tr("스크립트 검색")} onChange={({detail})=>{setFilter(detail.filteringText);setPage(1);}}/>} pagination={<Pagination currentPageIndex={Math.min(page,pages)} pagesCount={pages} onChange={({detail})=>setPage(detail.currentPageIndex)} ariaLabels={{nextPageLabel:tr("다음 페이지"),previousPageLabel:tr("이전 페이지"),pageLabel:n=>tr("{0} 페이지", [n])}}/>} columnDefinitions={[
      {id:"script",header:tr("스크립트"),cell:r=><><Box variant="strong">{r.label||r.script_id}</Box><div className="settings-source">{r.path}</div></>},
      {id:"enabled",header:tr("수집 여부"),cell:r=><span className="settings-nowrap"><Checkbox ariaLabel={r.script_id+tr(" 수집 여부")} checked={!!r.enabled} disabled={disabled||!!registration||r.supported===false} onChange={({detail})=>update(r,{enabled:detail.checked})}>{r.enabled?tr("포함"):tr("제외")}</Checkbox></span>},
      {id:"tier",header:tr("배치 주기"),cell:r=>r.supported===false?<Box color="text-status-inactive">{tr("지원하지 않음")}</Box>:<Select expandToViewport ariaLabel={r.script_id+tr(" 배치 주기")} options={options} selectedOption={choice(r.tier,options)} disabled={disabled||!!registration||r.supported===false} onChange={({detail})=>update(r,{tier:detail.selectedOption.value})}/>},
      {id:"limits",header:tr("적용 조건"),cell:r=>r.reason||tr("원본 검증 후 생성기에 반영")},
      {id:"source",header:tr("내용"),cell:r=><span className="settings-nowrap"><Button variant="link" disabled={!!registration} onClick={()=>edit(r)}>{tr("원본 보기 / 편집")}</Button></span>},
    ]} empty={<Box>{tr("이 엔진의 배치 가능한 커스텀 스크립트가 없습니다. 지원되는 엔진은 신규 추가 버튼으로 수집 항목을 등록하세요.")}</Box>}/>
    {data.supported===false&&<Alert type="warning">{data.reason}</Alert>}
    <Notes items={data.notes}/>
    {script&&<Container header={<Header variant="h2" description={script.path}>{tr("원본 스크립트")}</Header>}><SpaceBetween size="m"><Notes items={[script.validation_note]}/><Textarea ariaLabel={tr("기존 수집 스크립트 내용")} rows={16} value={content} disabled={disabled||!script.editable} onChange={({detail})=>{setContent(detail.value);onDraft({section:"scripts",payload:{path:script.path,content:detail.value}});}}/><Alert type="info">{tr("임의 명령은 실행하지 않습니다. 읽기 전용 검증과 변경 승인 후 원본 구성 파일을 저장합니다.")}</Alert></SpaceBetween></Container>}
  </SpaceBetween>;
}

