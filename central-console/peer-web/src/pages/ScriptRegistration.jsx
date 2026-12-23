import {useState} from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Textarea from "@cloudscape-design/components/textarea";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const TIERS=[{value:"realtime",label:t("초 단위")},{value:"standard",label:t("분 단위")},{value:"deep",label:t("시간 단위")}];
const TYPES=[{value:"GAUGE",label:t("GAUGE · 현재값")},{value:"COUNTER",label:t("COUNTER · 누적값")},{value:"LABEL",label:t("LABEL · 구분값")}];
const ENGINES={mysql:"MySQL / Aurora MySQL",postgresql:"PostgreSQL / Aurora PostgreSQL",sqlserver:"SQL Server",oracle:"Oracle"};
const NAME=/^[a-z][a-z0-9_]*$/;
const IDENT=/^[a-z_][a-z0-9_]*$/;
const emptyMetric=()=>({column:"",usage:"GAUGE",description:""});
const bytes=text=>new TextEncoder().encode(text).length;
export default function ScriptRegistration({engine,catalog,disabled,onDraft,onCancel}) {
  const [name,setName]=useState("");const [tier,setTier]=useState("standard");const [query,setQuery]=useState("");
  const [metrics,setMetrics]=useState([emptyMetric()]);const [enabled,setEnabled]=useState(false);const [attempted,setAttempted]=useState(false);
  const engineInfo=catalog.engines?.find(e=>e.engine===engine);
  const blocked=disabled||engineInfo?.supported!==true||!catalog.source_hash;
  const nameError=(engine==="postgresql"&&(!name.startsWith("aki_")||!name.slice(4).replaceAll("_", "")))?t("PostgreSQL 등록 이름은 aki_ 접두와 뒤의 식별자가 필요합니다."):!NAME.test(name)||name.length>50?t("영문 소문자로 시작하는 소문자·숫자·밑줄 1~50자를 입력하세요."):"";
  const queryError=!query.trim()?t("수집할 읽기 전용 SQL을 입력하세요."):query.length>20000?t("SQL은 20,000자 이내로 입력하세요."):"";
  const metricErrors=metrics.map(m=>({column:!IDENT.test(m.column)||m.column.length>64?t("SQL 결과 컬럼 별칭을 소문자·숫자·밑줄 1~64자로 입력하세요."):metrics.filter(x=>x.column===m.column).length>1?t("같은 컬럼을 중복 등록할 수 없습니다."):"",description:!m.description.trim()?t("이 값의 의미와 단위를 입력하세요."):m.description.length>200?t("설명은 200자 이내로 입력하세요."):""}));
  const groupError=!metrics.some(m=>m.usage!=="LABEL")?t("GAUGE 또는 COUNTER 컬럼이 하나 이상 필요합니다."):metrics.filter(m=>m.usage==="LABEL").length>5?t("LABEL은 최대 5개까지 등록할 수 있습니다."):"";
  const invalid=!!(nameError||queryError||groupError||metricErrors.some(e=>e.column||e.description));
  function pending(){onDraft({section:"script_registration",pending:true});}
  function updateMetric(index,patch){setMetrics(metrics.map((m,i)=>i===index?{...m,...patch}:m));pending();}
  function prepare(){setAttempted(true);if(blocked||invalid)return;onDraft({section:"script_registration",payload:{engine,tier,name,query,metrics,enabled,source_hash:catalog.source_hash}});}
  const paths=engine==="oracle"?[`custom-metrics/oracle/official/${tier}.yaml`,`custom-metrics/oracle/${tier}.yaml`]:[`custom-metrics/${engine}/${tier}.yaml`];
  const emitted=name&&!nameError?metrics.filter(m=>m.usage!=="LABEL"&&IDENT.test(m.column)).map(m=>`${engine==="oracle"?"oracledb_":""}${name}_${m.column}`):[];
  const example=engine==="oracle"?"SELECT COUNT(*) AS active_count FROM v$session WHERE status = 'ACTIVE'":engine==="postgresql"?"SELECT COUNT(*) AS active_count FROM pg_stat_activity WHERE state = 'active'":engine==="sqlserver"?"SELECT COUNT(*) AS active_count FROM sys.dm_exec_requests":"SELECT COUNT(*) AS active_count FROM information_schema.PROCESSLIST WHERE COMMAND <> 'Sleep'";
  return <Container header={<Header variant="h2" description={t("{0} · 기존 파일을 직접 편집하지 않고 수집 항목 한 개를 추가합니다.", [ENGINES[engine]||engine])} actions={<Button onClick={onCancel}>{t("신규 등록 취소")}</Button>}>{t("신규 커스텀 스크립트")}</Header>}>
    <SpaceBetween size="l">
      <Alert type="info" header={t("작성 → 변경안 검증 → 승인 → 구성 저장")}>{t("이 화면은 SQL을 실행하지 않습니다. 기본은 수집 제외이며, 실제 수집에는 별도 배포가 필요합니다. AI 호출 조건·진단 액션은 자동으로 추가하지 않습니다.")}</Alert>
      {engineInfo?.reason&&<Alert type={engineInfo.supported?"info":"warning"}>{engineInfo.reason}</Alert>}
      <ColumnLayout columns={2}>
        <FormField label={t("스크립트 식별자")} description={t("엔진 내에서 중복되지 않는 수집 블록 이름")} constraintText={engine==="postgresql"?t("aki_ 접두 필수 · 소문자·숫자·밑줄 최대 50자"):t("소문자로 시작, 소문자·숫자·밑줄 최대 50자")} errorText={attempted?nameError:undefined}><Input ariaLabel={t("신규 스크립트 식별자")} value={name} disabled={blocked} placeholder={engine==="postgresql"?"aki_active_sessions":"custom_active_sessions"} onChange={({detail})=>{setName(detail.value);pending();}}/></FormField>
        <FormField label={t("배치 주기")} description={t("구체적인 간격은 엔진별 수집 주기를 따르며, 이 주기가 포함된 등급의 대상에 적용됩니다.")}><Select ariaLabel={t("신규 스크립트 배치 주기")} options={TIERS} selectedOption={TIERS.find(t=>t.value===tier)} disabled={blocked} onChange={({detail})=>{setTier(detail.selectedOption.value);pending();}}/></FormField>
      </ColumnLayout>
      <FormField label={t("읽기 전용 수집 SQL")} description={t("SELECT 또는 WITH 단일 문장(끝의 세미콜론 제외). 아래 소문자 컬럼 이름과 SQL 결과 별칭을 일치시키세요.")} constraintText={t("{0} / 20,000자 · {1} bytes · 예시는 입력 안내이며 자동 저장하지 않습니다.", [query.length.toLocaleString(), bytes(query).toLocaleString()])} errorText={attempted?queryError:undefined}>
        <Textarea ariaLabel={t("신규 수집 SQL")} rows={7} value={query} disabled={blocked} placeholder={example} onChange={({detail})=>{setQuery(detail.value);pending();}}/>
      </FormField>
      <SpaceBetween size="m">
        <Header variant="h3" counter={`(${metrics.length}/16)`} description={t("SQL이 반환하는 컬럼의 용도와 단위를 지정합니다. 설명은 최대 200자입니다.")} actions={<Button disabled={blocked||metrics.length>=16} onClick={()=>{setMetrics([...metrics,emptyMetric()]);pending();}}>{t("결과 컬럼 추가")}</Button>}>{t("수집할 결과 컬럼")}</Header>
        {metrics.map((m,i)=><div key={i}><ColumnLayout columns={4}>
          <FormField label={t("컬럼 {0}", [i+1])} errorText={attempted?metricErrors[i].column:undefined}><Input ariaLabel={t("결과 컬럼 {0}", [i+1])} value={m.column} disabled={blocked} placeholder="active_count" onChange={({detail})=>updateMetric(i,{column:detail.value})}/></FormField>
          <FormField label={t("유형")}><Select ariaLabel={t("컬럼 {0} 유형", [i+1])} options={TYPES} selectedOption={TYPES.find(t=>t.value===m.usage)} disabled={blocked} onChange={({detail})=>updateMetric(i,{usage:detail.selectedOption.value})}/></FormField>
          <FormField label={t("설명 / 단위")} errorText={attempted?metricErrors[i].description:undefined}><Input ariaLabel={t("컬럼 {0} 설명", [i+1])} value={m.description} disabled={blocked} placeholder={t("활성 세션 수 (개)")} onChange={({detail})=>updateMetric(i,{description:detail.value})}/></FormField>
          <FormField label={t("컬럼 관리")}><Button ariaLabel={t("결과 컬럼 {0} 삭제", [i+1])} disabled={blocked||metrics.length===1} onClick={()=>{setMetrics(metrics.filter((_,n)=>n!==i));pending();}}>{t("삭제")}</Button></FormField>
        </ColumnLayout></div>)}
        {attempted&&groupError&&<Alert type="error">{groupError}</Alert>}
        {metrics.some(m=>m.usage==="LABEL")&&<Alert type="warning">{t("LABEL에 SQL 원문·세션 ID·개인정보를 넣지 마세요. 값의 종류가 많으면 시계열이 과도하게 늘어날 수 있습니다.")}</Alert>}
      </SpaceBetween>
      {!!emitted.length&&<Box color="text-body-secondary">{tx("노출될 메트릭 이름: {0}", [emitted.join(" · ")])}</Box>}
      <Checkbox ariaLabel={t("신규 스크립트 수집 포함")} checked={enabled} disabled={blocked} onChange={({detail})=>{setEnabled(detail.checked);pending();}}>{t("배포 후 수집에 포함 (기본: 제외)")}</Checkbox>
      {enabled&&<Alert type="warning">{t("이 설정을 배포하면 선택한 주기로 DB 조회가 추가됩니다. 읽기 전용 계정·권한과 실행 부하를 먼저 검토하세요. 저장만으로 실행하지 않습니다.")}</Alert>}
      {engine==="postgresql"&&<Alert type="warning">{t("PostgreSQL 신규 등록 SQL은 보수적 정적 검사로 인용 식별자와 일부 복잡한 괄호 표현식·서브쿼리를 거부합니다. master DB에서 1회 실행하며, 동일 LABEL 조합이 여러 행에 나오면 해당 블록 지표가 빠질 수 있습니다(exporter v0.16에서 행 오류가 드러나지 않을 수 있음). MATERIALIZED 구문이 필요한 PG12+ 대상에서만 게시하고 최소 권한·DB별 결과를 별도로 검증하세요.")}</Alert>}
      <Box color="text-body-secondary">{tx("저장 대상: {0}{1}", [paths.join(" · "), engine==="mysql"?t(" · sql-exporter 생성물도 함께 동기화"):engine==="oracle"?t(" · 공식/커뮤니티 형식 함께 반영"):""])}</Box>
      <Alert type="info">{t("정적 검증은 실DB 문법·권한·성능, 결과 컬럼의 실제 존재나 모든 함수의 무해성을 보장하지 않습니다. 실제 적용 전 최소 권한 계정으로 별도 검증해야 합니다. 신규 등록의 자동 되돌리기는 지원하지 않습니다. 저장 후 중단하려면 기존 목록에서 수집 제외로 변경하세요.")}</Alert>
      <SpaceBetween direction="horizontal" size="s"><Button variant="primary" disabled={blocked} onClick={prepare}>{t("등록 내용으로 변경안 준비")}</Button><Box color="text-body-secondary">{t("다음 단계에서 사유를 입력하고 검증된 파일 차이를 검토합니다.")}</Box></SpaceBetween>
    </SpaceBetween>
  </Container>;
}
