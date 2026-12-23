import {useState} from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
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
import Table from "@cloudscape-design/components/table";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

// id 형식은 서버가 렌더러(ID_RE)에서 읽어 catalog.limits.id_pattern 으로 내려 준다(전체 일치로 검사). 화면은 같은 식을 미리 보여 줄 뿐이고
// 최종 판정은 서버·렌더러(parse_registry)가 한다. 아직 catalog 가 없을 때를 위한 기본값은 계약 값(console_ 접두 + 소문자 시작 48자 이내)이다.
const ID_DEFAULT="console_[a-z][a-z0-9_]{0,47}";
const idRegex=pattern=>{try{return new RegExp("^(?:"+(pattern||ID_DEFAULT)+")$");}catch{return new RegExp("^(?:"+ID_DEFAULT+")$");}};
const hasBad=text=>/[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202f\u2060-\u206f\ufeff]/.test(text);
export default function RedisScriptRegistration({catalog,disabled,onDraft,onCancel}) {
  const [id,setId]=useState("");const [field,setField]=useState("");const [description,setDescription]=useState("");
  const [enabled,setEnabled]=useState(false);const [attempted,setAttempted]=useState(false);
  const items=catalog.items||[];const limits=catalog.limits||{};const collection=catalog.collection||{};
  const blocked=disabled||catalog.supported!==true||!catalog.source_hash;
  const full=items.length>=(limits.max_items||20);
  const idError=!idRegex(limits.id_pattern).test(id)?t("console_ 로 시작하고 소문자 영문으로 이어지는 소문자·숫자·밑줄 식별자(전체 최대 56자)를 입력하세요."):items.some(i=>i.id===id)?t("이미 등록된 id 입니다."):"";
  const fieldError=!field.trim()||field!==field.trim()||field.length>64||hasBad(field)?t("INFO 필드 이름을 입력하세요(앞뒤 공백·제어 문자 불가)."):"";
  const descError=!description.trim()||description!==description.trim()||description.length>(limits.description_max||200)||hasBad(description)?t("설명을 1~{0}자로 입력하세요(제어·bidi 문자 불가).", [limits.description_max||200]):"";
  const invalid=!!(idError||fieldError||descError)||full;
  const fieldOptions=(catalog.fields||[]).map(value=>({value,label:value}));
  function pending(){onDraft({section:"script_registration",pending:true});}
  function draft(payload){onDraft({section:"script_registration",payload:{engine:"redis",source_hash:catalog.source_hash,...payload}});}
  function create(){setAttempted(true);if(blocked||invalid)return;draft({action:"create",item:{id,command:"INFO_FIELD",args:{field},enabled,description}});}
  const act=(row,action)=><Button ariaLabel={`${row.id} ${action}`} disabled={blocked} onClick={()=>draft({action,id:row.id})}>{action==="enable"?t("사용"):action==="disable"?t("사용 안 함"):t("삭제")}</Button>;
  return <Container header={<Header variant="h2" description={t("Valkey / Redis · 기존 INFO 1회 응답의 숫자 필드를 지표로 추가합니다. 자유 Lua·키 조회는 등록할 수 없습니다.")} actions={<Button onClick={onCancel}>{t("닫기")}</Button>}>{t("Valkey / Redis 수집 항목 등록")}</Header>}>
    <SpaceBetween size="l">
      <Alert type="info" header={t("작성 → 변경안 검증 → 승인 → 구성 저장 → 운영 반영(게시)")}>{tx("이 화면은 Redis 명령을 실행하지 않습니다. 등록 항목은 매 수집(exporter scrape)마다 기존 INFO 응답에서 파생되며 {0}입니다. {1}", [<b>{t("추가 Redis 명령은 0건")}</b>, collection.tier_note])}</Alert>
      {catalog.reason&&<Alert type="warning">{catalog.reason}</Alert>}
      <Table trackBy="id" items={items} header={<Header variant="h3" counter={`(${items.length}/${limits.max_items||20})`}>{t("등록된 항목")}</Header>} columnDefinitions={[
        {id:"id",header:t("식별자 (redis_script_values key)"),cell:r=><Box variant="strong">{r.id}</Box>},
        {id:"field",header:t("INFO 필드"),cell:r=>r.args?.field},
        {id:"description",header:t("설명"),cell:r=>r.description},
        {id:"when",header:t("수집 시점"),cell:r=>r.enabled?t("매 수집(tier 무관) · 추가 명령 0"):t("수집 제외")},
        {id:"state",header:t("상태"),cell:r=>r.enabled?<Badge color="green">{t("사용")}</Badge>:<Badge>{t("사용 안 함")}</Badge>},
        {id:"actions",header:t("변경안 준비"),cell:r=><SpaceBetween direction="horizontal" size="xs">{act(r,r.enabled?"disable":"enable")}{act(r,"delete")}</SpaceBetween>},
      ]} empty={<Box>{t("등록된 항목이 없습니다. 아래에서 INFO 필드 항목을 추가하세요.")}</Box>}/>
      <SpaceBetween size="m">
        <Header variant="h3" description={t("저장 시 변경 대상은 레지스트리 파일 하나뿐이며 원본 Lua 는 편집하지 않습니다.")}>{t("새 항목")}</Header>
        <ColumnLayout columns={3}>
          <FormField label={t("식별자")} description={t("redis_script_values{key=...} 로 노출될 이름")} errorText={attempted?idError:undefined}><Input ariaLabel={t("신규 Redis 항목 식별자")} value={id} disabled={blocked||full} placeholder="console_example" onChange={({detail})=>{setId(detail.value);pending();}}/></FormField>
          <FormField label={t("INFO 필드")} description={t("기존 INFO 응답의 숫자 필드(허용 목록은 렌더러가 판정)")} errorText={attempted?fieldError:undefined}>
            {fieldOptions.length?<Select ariaLabel={t("신규 Redis INFO 필드")} expandToViewport options={fieldOptions} selectedOption={fieldOptions.find(o=>o.value===field)||null} disabled={blocked||full} placeholder={t("필드 선택")} onChange={({detail})=>{setField(detail.selectedOption.value);pending();}}/>
              :<Input ariaLabel={t("신규 Redis INFO 필드")} value={field} disabled={blocked||full} placeholder="evicted_keys" onChange={({detail})=>{setField(detail.value);pending();}}/>}</FormField>
          <FormField label={t("설명 / 단위")} errorText={attempted?descError:undefined}><Input ariaLabel={t("신규 Redis 항목 설명")} value={description} disabled={blocked||full} placeholder={t("축출된 키 수 (개)")} onChange={({detail})=>{setDescription(detail.value);pending();}}/></FormField>
        </ColumnLayout>
        <Checkbox ariaLabel={t("신규 Redis 항목 수집 포함")} checked={enabled} disabled={blocked||full} onChange={({detail})=>{setEnabled(detail.checked);pending();}}>{t("게시 후 수집에 포함 (기본: 제외)")}</Checkbox>
        {full&&<Alert type="warning">{tx("등록 항목이 최대({0}개)에 도달했습니다. 기존 항목을 삭제한 뒤 추가하세요.", [limits.max_items||20])}</Alert>}
        {enabled&&<Alert type="warning">{tx("운영 반영(게시) 뒤 exporter 가 새 Lua 를 읽으면 매 scrape 에 지표 {0} 가 추가됩니다. 없는 INFO 필드는 지표가 나오지 않을 뿐이며 다른 지표에는 영향이 없어야 합니다(렌더러 계약).", [id||"<id>"])}</Alert>}
        <SpaceBetween direction="horizontal" size="s"><Button variant="primary" disabled={blocked||full} onClick={create}>{t("등록 내용으로 변경안 준비")}</Button><Box color="text-body-secondary">{tx("저장 대상: {0}", [catalog.registry_path])}</Box></SpaceBetween>
      </SpaceBetween>
      <Alert type="info">{t("게시 결과는 '게시됨 · 수집 확인 안 됨'이며 '검증됨'이 아닙니다. 중앙 ConfigMap(redis-custom-lua) 내용 해시만 정확 대조하고, exporter 적재·실제 수집은 이 화면이 증명하지 않습니다.")}</Alert>
    </SpaceBetween>
  </Container>;
}
