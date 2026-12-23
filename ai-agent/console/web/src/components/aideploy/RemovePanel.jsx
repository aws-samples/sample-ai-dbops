// AI 스택 제거: 제거 전 점검, 삭제 순서, 완전히 삭제되는 것과 남는 것, 확인 문구(delete <환경 이름>) 입력.
// 이 콘솔이 배포한 스택만 지운다. 무엇을 지울 수 있는지는 서버의 제거 계획(GET /api/ai-deploy/removal-plan)이 정한다.
import { useCallback, useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import { api } from "../../api.js";
import { AI_DEPLOY_API, AI_DEPLOY_HREF, errorText, isBlocked, jobHref, planLines } from "../../ai-deploy-model.js";
import { navigate } from "../../shell-model.js";
import CheckList from "./CheckList.jsx";
import { StackPlanTable } from "./PlanPreview.jsx";
import TypedConfirmModal from "./TypedConfirmModal.jsx";
import { t, ko } from "../../i18n.js";
import { tx } from "../../i18n-jsx.js";

const lines = (items, empty) => ((items || []).length
  ? <ul className="md-list">{items.map((x) => <li key={x}>{x}</li>)}</ul> : <Box>{empty}</Box>);

// 받은 제거 계획만 그린다 (조회와 요청은 아래 RemovePanel 이 맡는다)
const DISCONNECT_HEADER = t("제거를 시작하면 이 콘솔의 AI 장애 대응 화면은 바로 연결이 끊깁니다");
// 서버의 참고 문장은 한국어로 온다: 제목과 같은 문장인지는 한국어 원문으로 견준다 (영어 화면에서 번역된 제목과 견주면
// 같은 문장이 제목과 목록에 두 번 보인다)
const DISCONNECT_NOTE = ko("제거를 시작하면 이 콘솔의 AI 장애 대응 화면은 바로 연결이 끊깁니다");

export function RemoveView({ envelope, loading = false, error = null, busy = false, onReload, onRemove, onField }) {
  const plan = envelope?.plan;
  const blocked = isBlocked(envelope);
  // 서버의 참고 문장 가운데 이 안내의 제목과 같은 문장은 한 번만 보인다
  const notes = (plan?.notes || []).filter((note) => typeof note === "string" && note && !note.startsWith(DISCONNECT_NOTE));
  return (
    <ContentLayout header={<Header variant="h1" description={t("이 콘솔이 배포한 AI 스택을 배포의 역순으로 지웁니다. 이 콘솔이 만들지 않은 스택은 건드리지 않습니다.")}
      actions={<SpaceBetween direction="horizontal" size="xs">
        <Button href={AI_DEPLOY_HREF.status}>{t("배포 상태")}</Button>
        <Button iconName="refresh" loading={loading} disabled={busy} onClick={onReload}>{t("다시 점검")}</Button>
        <Button variant="primary" loading={busy} disabled={blocked || loading}
          disabledReason={blocked && plan ? t("오류로 표시된 점검을 먼저 해결하세요.") : undefined} onClick={onRemove}>{t("제거")}</Button>
      </SpaceBetween>}>{t("AI 스택 제거")}</Header>}>
      <SpaceBetween size="l">
        <Alert type="warning" header={DISCONNECT_HEADER}>
          {t("스택이 지워지는 동안 조사를 시작할 수 없습니다. 제거가 실패하거나 취소되면 남아 있는 스택에 다시 연결합니다. 알람 자동 시작이 켜져 있으면 제거할 수 없습니다. 먼저 끄고 다시 배포하세요.")}
          {notes.length > 0 && <ul className="md-list">{notes.map((note) => <li key={note}>{note}</li>)}</ul>}
        </Alert>
        {error && <Alert type="error" header={t("제거 계획을 만들지 못했습니다")} action={<Button onClick={onReload}>{t("다시 시도")}</Button>}>{errorText(error)}</Alert>}
        {!envelope && !error && <Box padding="l"><Spinner /> {t("제거 계획을 만들고 점검하는 중입니다.")}</Box>}
        {envelope && (
          <Container header={<Header variant="h2" description={t("오류가 하나라도 있으면 제거를 시작할 수 없습니다.")}>{t("제거 전 점검")}</Header>}>
            <CheckList checks={envelope.checks} onField={onField} />
          </Container>
        )}
        {plan && (
          <Container header={<Header variant="h2" description={t("위에서부터 차례로 지웁니다. 앞 스택이 지워져야 다음 스택으로 넘어갑니다.")}>{t("삭제 순서")}</Header>}>
            <StackPlanTable stacks={plan.stacks} removal />
          </Container>
        )}
        {plan && (
          <ColumnLayout columns={2}>
            <Container header={<Header variant="h2" description={t("스택과 함께 사라지며 되돌릴 수 없습니다.")}>{t("완전히 삭제되는 것")}</Header>}>
              {lines(planLines(plan.deletes), t("삭제되는 데이터가 없습니다."))}
            </Container>
            <Container header={<Header variant="h2" description={t("제거 뒤에도 남습니다. 필요 없으면 직접 정리하세요.")}>{t("남는 것")}</Header>}>
              {lines(planLines(plan.retained), t("남는 리소스가 없습니다."))}
            </Container>
          </ColumnLayout>
        )}
      </SpaceBetween>
    </ContentLayout>
  );
}

export default function RemovePanel({ notify, onField, onChanged }) {
  const [envelope, setEnvelope] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try { setEnvelope(await api(AI_DEPLOY_API.removalPlan)); }
    catch (e) { setEnvelope(null); setError(e); }
    finally { setLoading(false); }
  }, []);
  useEffect(() => { load(); }, [load]);

  const remove = async (confirm) => {
    setOpen(false);
    if (loading || isBlocked(envelope)) return;          // 점검을 통과한 제거 계획이 있을 때만 보낸다 (서버도 같은 점검을 다시 한다)
    setBusy(true);
    try {
      const started = await api(AI_DEPLOY_API.remove, { method: "POST", body: { confirm, digest: envelope.digest } });
      onChanged?.();
      navigate(jobHref(started.job_id));
    } catch (e) {
      notify("error", errorText(e));
      // 계획이 바뀌었거나 점검에 걸렸으면 새 계획과 점검 결과를 보여 준다
      if (["plan_changed", "preflight_failed", "state_conflict", "job_running"].includes(e.code)) { onChanged?.(); load(); }
    } finally { setBusy(false); }
  };

  const plan = envelope?.plan;
  return (
    <>
      <RemoveView envelope={envelope} loading={loading} error={error} busy={busy} onReload={load} onRemove={() => setOpen(true)} onField={onField} />
      <TypedConfirmModal visible={open} title={t("AI 스택 제거")} expected={plan?.confirm_text || ""} subject={t("문구")} actionLabel={t("제거")}
        danger={t("조사 이력, 승인 기록, 에이전트 계정 시크릿이 스택과 함께 삭제됩니다. 되돌릴 수 없습니다.")}
        onCancel={() => setOpen(false)} onConfirm={remove}>
        <Box>{tx("스택 {0}개를 지웁니다. S3 버킷과 DB 계정은 남습니다.", [(plan?.stacks || []).filter((s) => s.operation === "delete").length])}</Box>
      </TypedConfirmModal>
    </>
  );
}
