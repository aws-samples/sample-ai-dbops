import { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import Textarea from "@cloudscape-design/components/textarea";
import { fmtRecordedTime } from "../format.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const ENGINES = {mysql:"MySQL", postgresql:"PostgreSQL", sqlserver:"SQL Server", oracle:"Oracle", redis:"Valkey / Redis", valkey:"Valkey", dynamodb:"DynamoDB"};
const STATES = {up:["success",t("수집 관측 확인")], collecting:["success",t("스크레이프 수집 확인")], partial:["warning",t("수집 일부 미확인/실패")], down:["error",t("수집/연결 실패")], stale:["warning",t("오래된 관측")], timestamp_missing:["pending",t("관측 시각 미확인")], missing:["pending",t("관측에서 누락")], no_data:["pending",t("관측 없음")], limit:["warning",t("조회 한도 초과")], not_observable:["pending",t("서버별 관측 미지원")], unknown:["pending",t("수집 미확인")], unavailable:["pending",t("연결 필요")], ambiguous:["warning",t("대상 식별 모호")]};
const SOURCES = {daily_declared:t("일일 수집 선언"),exclusion_saved:t("저장된 제외 설정"),manual:t("수동 등록"), declared:t("설정 선언"), static:t("설정 선언"), configured:t("설정 선언"), observed:t("운영 관측"), prometheus:"Prometheus", cloudwatch:"CloudWatch", discovery:t("자동발견")};
const SOURCE_NAMES = {manual_registry:t("수동 등록부"),production_config:t("배포 설정의 DB (config.yaml)"),daily_declared:t("일일 수집 선언"),prometheus_up:t("Prometheus 실제 관측")};
const SOURCE_STATES = {ok:t("조회됨"),empty:t("등록 항목 없음"),missing:t("설정 파일 없음"),partial:t("일부만 확인"),error:t("읽기 실패"),not_loaded:t("운영 조회 전"),unavailable:t("연결·조회 불가"),limit:t("조회 상한 초과")};
const REASONS = {observation_not_loaded:t("운영 관측을 아직 조회하지 않았습니다."),observation_unavailable:t("운영 관측에 연결하지 못했습니다."),observation_limit:t("운영 관측의 조회 상한을 넘었습니다."),observation_old:t("이전 관측이 오래되어 다시 확인해야 합니다."),observation_future:t("관측 시각이 미래여서 다시 확인해야 합니다."),observation_partial:t("관측 응답 일부를 확인하지 못했습니다."),unidentified_series:t("대상 식별 불가 계열이 있습니다."),out_of_scope_series_skipped:t("다른 클러스터 관측 계열을 제외했습니다."),unscoped_series_present:t("클러스터 라벨 없는 계열이 있어 목록에서 제외했습니다. 수집기 라벨 배선을 확인하세요."),unscoped_check_unknown:t("클러스터 라벨 누락 여부를 확인하지 못했습니다."),scope_limited_to_prometheus_up:t("기본 Exporter의 스크레이프와 Redis/Valkey 연결 상태만 확인하며 AWS 전체 DB·CloudWatch 수집을 포함하지 않습니다."),account_id_unknown:t("대상 계정 미확인"),region_unknown:t("대상 리전 미확인"),cluster_unknown:t("대상 클러스터 미확인"),cluster_label_missing:t("클러스터 라벨이 없어 조회만 연결했습니다. 이 관측에서 감시 제외 설정은 만들지 않습니다."),engine_not_excludable:t("이 엔진의 서버별 감시 제외는 지원하지 않음"),daily_target_scope_unknown:t("일일 수집은 실시간 감시 제외로 중단되지 않음"),instance_unknown:t("대상 식별자 미확인"),engine_unknown:t("대상 엔진 미확인"),manual_engine_unknown:t("수동 대상 엔진 미확인")};
const reasonText = value => REASONS[value] || (value?.startsWith("source_error:")?t("등록·설정 파일을 읽지 못했습니다."):value?.startsWith("source_partial:")?t("등록·설정 파일의 일부만 확인했습니다."):value);
const option = (value, options) => options.find(x => x.value === value) || {value,label:value};
const sourceText = row => (row.sources?.length ? row.sources : [row.source]).filter(Boolean).map(x => SOURCES[typeof x === "string" ? x : x.kind] || (typeof x === "string" ? x : x.kind)).join(" · ");
const status = row => row.collection?.status || "unknown";
const excluded = row => row.excluded === true || row.exclusion?.excluded === true;

export default function TargetManagement({data, disabled, onDraft, beforeSwitch, onNetworkCheck, networkEnabled=false, networkBusy=false, networkReport=null, networkError=""}) {
  const [filter,setFilter] = useState("");
  const [engine,setEngine] = useState("all");
  const [state,setState] = useState("all");
  const [page,setPage] = useState(1);
  const [selected,setSelected] = useState([]);
  const [form,setForm] = useState(null);
  const [operation,setOperation] = useState("create");
  const [error,setError] = useState("");
  const [checkReason,setCheckReason] = useState("");
  useEffect(() => {setSelected([]);setForm(null);setError("");setCheckReason("");}, [data]);
  const rows = data.items || [];
  const catalog = data.catalog || {};
  const specs = catalog.engines?.supported || [];
  const row = selected[0];
  const matches = rows.filter(r => (engine === "all" || (r.engine_family||r.engine) === engine) &&
    (state === "all" || (state === "excluded" ? excluded(r) : state === "unknown" ? ["unknown","unavailable","missing","no_data","timestamp_missing","limit","not_observable"].includes(status(r)) : status(r) === state)) &&
    [r.id,r.host,r.engine,r.account_id,r.region,r.cluster,sourceText(r)].join(" ").toLowerCase().includes(filter.toLowerCase()));
  const pages = Math.max(1,Math.ceil(matches.length/15));
  const engineOptions = [{value:"all",label:t("전체 엔진")},...Object.entries(ENGINES).filter(([e]) => e !== "valkey").map(([value,label]) => ({value,label}))];
  const stateOptions = [{value:"all",label:t("전체 상태")},{value:"up",label:t("수집 관측 확인")},{value:"partial",label:t("수집 일부 미확인/실패")},{value:"down",label:t("수집/연결 실패")},{value:"stale",label:t("오래된 관측")},{value:"unknown",label:t("수집 미확인")},{value:"excluded",label:t("제외 설정됨")}];
  const newForm = spec => ({id:"",engine:spec.engine,host:"",port:String(spec.default_db_port),database:spec.default_database || "",service_name:spec.default_service_name || "",grade:"silver",secret:{name:"",keys:{}},tls:{mode:spec.tls_default,insecure_ack:""}});
  function begin(existing) {
    if (!beforeSwitch()) return;
    setError("");setOperation(existing ? "update" : "create");
    setForm(existing ? structuredClone(existing.manual_target) : specs.length ? newForm(specs.find(s=>s.engine==="mysql")||specs[0]) : null);
  }
  function patch(values) {const next={...form,...values};setForm(next);onDraft({section:"target_registration",payload:{operation,target:next},pending:true});}
  function prepare() {
    setError("");
    if (!form.id?.trim() || !form.host?.trim() || !form.secret?.name?.trim()) {setError(t("대상 ID, 호스트, 기존 Secret 이름을 입력하세요."));return;}
    if (!/^\d+$/.test(String(form.port)) || Number(form.port)<1 || Number(form.port)>65535) {setError(t("포트는 1~65535 정수로 입력하세요."));return;}
    const target={...form,id:form.id.trim(),host:form.host.trim(),port:Number(form.port),secret:{...form.secret,name:form.secret.name.trim()}};
    onDraft({section:"target_registration",payload:{operation,target}});
  }
  function exclusion() {
    if (!row || !beforeSwitch()) return;
    setForm(null);setError("");
    onDraft({section:"target_exclusions",payload:{operation:excluded(row)?"include":"exclude",selector:row.exclusion_selector}});
  }
  const spec=specs.find(x => x.engine === form?.engine);
  const tls=spec?.tls_assessment_by_mode?.[form?.tls?.mode];
  return <SpaceBetween size="l">
    <Alert type="info" header={t("등록된 대상과 실제 수집 상태를 함께 확인합니다")}>{t("전체 대상은 연결된 수집 출처의 범위입니다. 설정 등록만으로 수집 중이라고 표시하지 않으며, 관측이 없거나 오래되면 미확인으로 남깁니다. 실시간 감시 제외는 확인된 Prometheus 스크레이프 경로의 제외 설정입니다. Exporter readiness probe의 DB 조회와 별도 일일 배치 수집은 계속될 수 있으며, 자동 발견이 만든 다른 스크레이프 경로도 남을 수 있습니다. DB 서버나 데이터는 삭제하지 않습니다.")}</Alert>
    <Alert type="warning" header={t("네트워크 개방은 사용회사 담당입니다")}>{t("이 플랫폼은 VPC·서브넷·보안 그룹·방화벽 등의 네트워크 개방 및 설정 변경을 직접 수행하지 않습니다. 수집기에서 대상 DB로 접근하는 경로와 포트가 사전에 허용되어 있어야 정상적으로 등록 후 수집할 수 있습니다.")}</Alert>
    {data.coverage?.complete !== true && <Alert type="warning" header={t("전체 수집 서버 확인은 아직 불완전합니다")}>{reasonText(data.coverage?.reason) || t("운영 수집 출처가 연결되지 않아 등록·선언된 대상만 표시합니다.")}</Alert>}
    <ExpandableSection headerText={t("목록 출처와 확인 범위")}>
      <SpaceBetween size="s">{(data.coverage?.reasons||[]).map((value,i)=><Box key={i}>{reasonText(value)}</Box>)}
        <Table items={data.sources||[]} trackBy="id" columnDefinitions={[
          {id:"source",header:t("출처"),cell:r=>SOURCE_NAMES[r.id]||r.id},
          {id:"state",header:t("확인 상태"),cell:r=>SOURCE_STATES[r.status]||r.status},
          {id:"count",header:t("항목 수"),cell:r=>r.count==null?t("미확인"):r.count},
          {id:"reason",header:t("설명"),cell:r=>r.reason||r.path||""},
        ]} empty={<Box>{t("출처 정보를 읽지 못했습니다.")}</Box>}/>
      </SpaceBetween>
    </ExpandableSection>
    {data.exclusions?.status==="invalid"&&<Alert type="error">{t("감시 제외 설정을 읽을 수 없습니다. 상태를 확인한 뒤 다시 시도하세요.")}</Alert>}
    {error && <Alert type="error">{error}</Alert>}
    <Table wrapLines trackBy="key" selectionType="single" selectedItems={selected}
      onSelectionChange={({detail}) => {if(beforeSwitch()){setSelected(detail.selectedItems);setForm(null);}}}
      ariaLabels={{selectionGroupLabel:t("감시 대상 선택"),itemSelectionLabel:(_,r)=>t("{0} 선택", [r.id])}}
      items={matches.slice((Math.min(page,pages)-1)*15,Math.min(page,pages)*15)}
      header={<Header variant="h2" counter={`(${matches.length})`} description={t("표시 목록 {0}건 · 설정과 운영 관측을 구분합니다.", [rows.length])}
        actions={<SpaceBetween direction="horizontal" size="xs">
          <Button variant="primary" iconName="add-plus" disabled={disabled || !specs.length} onClick={()=>begin(null)}>{t("셀프 매니지드 DB 등록")}</Button>
          <Button disabled={disabled || !row?.manual_target} onClick={()=>begin(row)}>{t("등록 정보 변경")}</Button>
          <Button disabled={disabled || !row?.exclusion_selector} onClick={exclusion}>{row && excluded(row)?t("실시간 감시 재포함"):t("실시간 감시 제외")}</Button>
        </SpaceBetween>}>{t("전체 감시 대상 서버")}</Header>}
      filter={<SpaceBetween size="s"><TextFilter filteringText={filter} filteringPlaceholder={t("서버 ID, 호스트, 계정, 리전 검색")} filteringAriaLabel={t("감시 대상 검색")} onChange={({detail})=>{setFilter(detail.filteringText);setPage(1);}}/>
        <SpaceBetween direction="horizontal" size="s"><Select ariaLabel={t("목록 엔진 필터")} options={engineOptions} selectedOption={option(engine,engineOptions)} onChange={({detail})=>{setEngine(detail.selectedOption.value);setPage(1);}}/><Select ariaLabel={t("수집 상태 필터")} options={stateOptions} selectedOption={option(state,stateOptions)} onChange={({detail})=>{setState(detail.selectedOption.value);setPage(1);}}/></SpaceBetween>
      </SpaceBetween>}
      pagination={<Pagination currentPageIndex={Math.min(page,pages)} pagesCount={pages} onChange={({detail})=>setPage(detail.currentPageIndex)} ariaLabels={{nextPageLabel:t("다음 페이지"),previousPageLabel:t("이전 페이지"),pageLabel:n=>t("{0} 페이지", [n])}}/>}
      columnDefinitions={[
        {id:"id",header:t("서버 / DB"),width:"25%",cell:r=><><Box variant="strong"><span className="settings-source">{r.id}</span></Box><div>{r.host ? `${r.host}${r.port?":"+r.port:""}` : t("호스트 미확인")}</div></>},
        {id:"engine",header:t("엔진 / 등록 방식"),width:"14%",cell:r=><>{ENGINES[r.engine]||ENGINES[r.engine_family]||r.engine}<div>{sourceText(r)||t("출처 미확인")}</div></>},
        {id:"scope",header:t("계정 · 리전 / 클러스터"),width:"18%",cell:r=><>{r.account_id||t("계정 미지정")} · {r.region||t("리전 미지정")}<div>{r.cluster||r.cluster_observed||t("클러스터 미확인")}</div>{r.observed_scope_basis==="configured_single_cluster_endpoint" && <div>{t("클러스터 근거: 전용 Prometheus 연결")}</div>}</>},
        {id:"collection",header:t("실제 수집 상태"),width:"23%",cell:r=>{const v=STATES[status(r)]||STATES.unknown;return <><StatusIndicator type={v[0]}>{v[1]}</StatusIndicator><div>{fmtRecordedTime(r.collection?.observed_at,t("관측 시각 없음"))}</div><div>{r.collection?.reason}</div></>;}},
        {id:"intent",header:t("감시 설정"),width:"20%",cell:r=><>{r.excluded===null?<StatusIndicator type="warning">{t("설정 상태 미확인")}</StatusIndicator>:excluded(r)?<StatusIndicator type="pending">{t("제외 설정 · 운영 반영 확인 필요")}</StatusIndicator>:t("실시간 감시 제외 설정 없음")}<div>{reasonText(r.exclusion_reason||r.exclusion_unavailable_reason||r.exclusion?.reason)||(!r.exclusion_selector?t("정확한 수집 식별자가 없어 제외할 수 없음"):"")}</div></>},
      ]}
      empty={<Box textAlign="center" padding="l">{filter || engine!=="all" || state!=="all"?t("검색 조건과 일치하는 대상이 없습니다."):t("표시할 등록·관측 대상이 없습니다. 운영 서버가 0대라는 뜻은 아닙니다. 셀프 매니지드 DB를 등록하거나 수집 출처를 연결하세요.")}</Box>}/>
    {row && <Box color="text-body-secondary">{tx("선택: {0}. {1}", [row.id, row.manual_target?t("등록 정보 변경은 이 수동 대상에만 적용합니다."):t("자동발견·정적 대상의 접속 정보는 원본 설정에서 관리합니다. 여기서는 정확한 범위가 확인된 대상의 감시를 제외할 수 있습니다.")])}</Box>}
    <Container header={<Header variant="h2" description={t("등록된 호스트·포트만, 사용자 요청 시 DNS와 TCP 연결을 확인합니다.")}>{t("수집 연결 점검")}</Header>}>
      <SpaceBetween size="s">
        <Box>{t("출발 위치가 수집기와 동일하다는 기술적 검증이 필요합니다. 단순 운영자 선언이나 콘솔 PC에서의 성공은 증거가 아닙니다. 이미 저장된 호스트·포트만 선택하며, 등록 파일 저장은 점검 통과나 운영 수집 시작을 뜻하지 않습니다.")}</Box>
        {!networkEnabled && <Alert type="info">{t("이 서버에는 수집 위치 네트워크 점검이 연결되지 않았습니다. 점검 결과는 미확인입니다. 사용회사 담당자가 네트워크를 먼저 열고, 별도 승인된 수집 위치에 점검기를 구성해야 합니다.")}</Alert>}
        <FormField label={t("점검 사유")} constraintText={t("3~500자. 비밀번호나 Secret 값은 입력하지 마세요.")}><Textarea ariaLabel={t("수집 연결 점검 사유")} value={checkReason} onChange={({detail})=>setCheckReason(detail.value)} rows={2}/></FormField>
        <Button disabled={disabled || !networkEnabled || !onNetworkCheck || networkBusy || !row || !(row.source==="manual" || (row.source==="declared" && data.variant==="production")) || !row.host || !row.port || checkReason.trim().length<3 || checkReason.length>500} loading={networkBusy} onClick={()=>{if(beforeSwitch())onNetworkCheck(row.key,checkReason.trim());}}>{t("선택한 DB 연결 점검")}</Button>
        {networkError && <Alert type="error">{networkError}</Alert>}
        {networkReport && <Alert type="warning" header={t("점검 결과: 수집기 연결 미확인")}>
          <SpaceBetween size="xs"><Box>{tx("대상: {0} · 구간: {1} · 코드: {2}", [networkReport.target_key||t("미확인"), networkReport.probe?.stage||t("미확인"), networkReport.probe?.code||t("미확인")])}</Box><Box>{tx("확인할 부분: {0}", [networkReport.probe?.guide||networkReport.note||t("출발 위치와 등록된 대상 구성을 확인하세요.")])}</Box><Box>{tx("출발 위치: {0} · 수집기와 동일한 출발 위치: {1} · 시각: {2} · 구성 버전: {3}", [networkReport.source||t("미확인"), networkReport.same_as_collector===true?t("확인"):t("미확인"), fmtRecordedTime(networkReport.checked_at,t("미확인")), networkReport.revision??t("미확인")])}</Box><Box>{t("이 결과는 수집기 연결 성공의 증거가 아닙니다. TLS·DB 로그인·SQL·실제 수집은 검사하지 않았습니다.")}</Box></SpaceBetween>
        </Alert>}
      </SpaceBetween>
    </Container>
    {form && spec && <Container header={<Header variant="h2" actions={<Button onClick={()=>{if(beforeSwitch())setForm(null);}}>{t("입력 취소")}</Button>}>{operation==="create"?t("신규 셀프 매니지드 DB"):t("수동 등록 정보 변경")}</Header>}>
      <SpaceBetween size="m">
        <Alert type="warning">{t("기본 Exporter 등록입니다. 커스텀 SQL·일일 수집은 별도 연결이 필요합니다. Secret을 생성하거나 연결 시험을 자동 실행하지 않습니다. 저장 후 수동 점검은 수집기 출발 위치를 검증할 수 있을 때만 별도로 가능합니다.")}</Alert>
        <ColumnLayout columns={2}>
          <FormField label={t("대상 ID")} constraintText={t("영문 소문자·숫자·하이픈, 63자 이하. 변경 시 ID와 엔진은 유지합니다.")}><Input ariaLabel={t("등록 대상 ID")} value={form.id} disabled={operation==="update"} onChange={({detail})=>patch({id:detail.value})}/></FormField>
          <FormField label={t("DB 엔진")}><Select ariaLabel={t("등록 DB 엔진")} disabled={operation==="update"} options={specs.map(s=>({value:s.engine,label:ENGINES[s.engine]||s.engine}))} selectedOption={{value:form.engine,label:ENGINES[form.engine]||form.engine}} onChange={({detail})=>{if(beforeSwitch()){setForm(newForm(specs.find(s=>s.engine===detail.selectedOption.value)));}}}/></FormField>
          <FormField label={t("DB 호스트")} constraintText={t("접속할 IP 또는 DNS 이름. URL·비밀번호를 넣지 마세요.")}><Input ariaLabel={t("등록 DB 호스트")} value={form.host} onChange={({detail})=>patch({host:detail.value})}/></FormField>
          <FormField label={t("DB 포트")}><Input ariaLabel={t("등록 DB 포트")} type="number" value={String(form.port)} onChange={({detail})=>patch({port:detail.value})}/></FormField>
          {spec.database_field && <FormField label={t("데이터베이스 이름")}><Input ariaLabel={t("등록 데이터베이스")} value={form.database||""} onChange={({detail})=>patch({database:detail.value})}/></FormField>}
          {spec.service_name_field && <FormField label={t("Oracle 서비스 이름")}><Input ariaLabel={t("등록 Oracle 서비스")} value={form.service_name||""} onChange={({detail})=>patch({service_name:detail.value})}/></FormField>}
          <FormField label={t("기존 Kubernetes Secret 이름")} constraintText={t("모니터링 네임스페이스 {0}. 비밀번호 원문 저장 금지.", [form.namespace||catalog.namespace])}><Input ariaLabel={t("등록 Secret 이름")} value={form.secret?.name||""} onChange={({detail})=>patch({secret:{...form.secret,name:detail.value}})}/></FormField>
          <FormField label={t("TLS 모드")}><Select ariaLabel={t("등록 TLS 모드")} options={spec.tls_modes.map(value=>({value,label:value}))} selectedOption={{value:form.tls.mode,label:form.tls.mode}} onChange={({detail})=>patch({tls:{mode:detail.selectedOption.value,insecure_ack:""}})}/></FormField>
        </ColumnLayout>
        <Box>{tx("필요한 Secret 키: {0}. 기존 사용자 정의 키와 고급 필드는 변경 시 보존합니다.", [Object.entries(spec.secret_keys||{}).map(([role,key])=>`${role}: ${form.secret?.keys?.[role]||key}`).join(", ")])}</Box>
        {tls?.live_verification_required && <Alert type="warning" header={t("TLS 설정을 코드만으로 입증할 수 없습니다")}>{tx("{0} 자동으로 안전하다고 간주하지 않습니다.", [spec.engine==="mysql"?t("MySQL의 TLS 설정은 Secret 안의 .my.cnf에서 확인해야 합니다."):t("이 모드에서는 암호화·서버 인증서 검증을 별도로 확인해야 합니다.")])}</Alert>}
        {tls?.live_verification_required && <FormField label={t("미확인 TLS 위험을 수용하는 사유")} constraintText={t("필요할 때만 명시적으로 작성하세요. 빈 값이면 등록 검증에서 거부합니다. TLS 검증을 완료했다는 증거가 아닙니다.")}><Textarea ariaLabel={t("등록 TLS 위험 수용 사유")} value={form.tls.insecure_ack||""} onChange={({detail})=>patch({tls:{...form.tls,insecure_ack:detail.value}})}/></FormField>}
        <Button disabled={disabled} onClick={prepare}>{t("등록 내용으로 변경안 준비")}</Button>
      </SpaceBetween>
    </Container>}
  </SpaceBetween>;
}
