import {useState} from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import {api} from "../api.js";
import {fmtRecordedTime} from "../format.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";
const STATUS={authorized:t("허용 기록만 있음 · 결과 미확정"),executed:t("실행 결과 기록 · 해결 여부 별도"),failed:t("실패 결과 기록"),blocked:t("실행 차단"),skipped:t("실행 생략"),awaiting_approval:t("승인 대기"),unknown:t("결과 판정 불가")};
export default function ActionReports({engine}){
  const [result,setResult]=useState(null);const [report,setReport]=useState(null);const [error,setError]=useState("");const [busy,setBusy]=useState(false);
  async function load(){setBusy(true);setError("");try{setResult(await api("/api/action-reports"));setReport(null);}catch(e){setResult(null);setReport(null);setError(e.message);}finally{setBusy(false);}}
  async function detail(id){setError("");try{setReport((await api(`/api/action-reports/${id}`)).report);}catch(e){setError(e.message);}}
  return <Container header={<Header variant="h2" description={t("실행기가 생성한 기록을 읽기 전용으로 조회합니다. 보고서 조회는 DB 조치를 실행하지 않습니다.")} actions={<Button loading={busy} onClick={load}>{t("사후 리포트 조회")}</Button>}>{t("조치내역 사후 리포트")}</Header>}><SpaceBetween size="m">
    {error&&<Alert type="warning">{error}</Alert>}
    {!result&&!error&&<Box>{t("관리자가 실행기의 리포트 폴더를 연결해야 조회할 수 있습니다. 샘플 보고서를 표시하지 않습니다.")}</Box>}
    {result&&<><Box>{result.source?.note}</Box>{(result.unreadable>0||result.truncated)&&<Alert type="warning">{tx("조회 제한 또는 읽기 실패가 있습니다. 읽기 실패 {0}개, 목록 잘림 {1}. 전체 실행 결과로 해석하지 마세요.", [result.unreadable, result.truncated?t("있음"):t("없음")])}</Alert>}
    <Table items={result.items.filter(r=>!engine||r.engine===engine)} trackBy="report_id" columnDefinitions={[
      ...(!engine?[{id:"engine",header:t("엔진"),cell:r=>r.engine||t("미확인")}]:[]),
      {id:"action",header:t("액션"),cell:r=><Button variant="link" onClick={()=>detail(r.report_id)}>{r.action}</Button>},
      {id:"target",header:t("대상"),cell:r=>r.target},
      {id:"status",header:t("기록 상태"),cell:r=>STATUS[r.status]||t("결과 판정 불가")},
      {id:"verify",header:t("사후 검증"),cell:r=>r.verification?.performed===true?t("검증 기록 있음 · 상세 확인"):t("검증 기록 없음 / 미수행")},
      {id:"time",header:t("기록 시각"),cell:r=>fmtRecordedTime(r.opened_at)},
    ]} empty={<Box>{t("연결된 폴더에서 이 엔진의 기록을 찾지 못했습니다. 실행이 없었다는 증거는 아닙니다.")}</Box>}/></>}
    {report&&<><Alert type="info">{t("실행 완료는 장애 해결 완료가 아닙니다. 정책 판정, 실제 결과와 사후 검증을 구분해 확인하세요.")}</Alert><pre className="settings-diff">{JSON.stringify(report,null,2)}</pre></>}
  </SpaceBetween></Container>;
}
