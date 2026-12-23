import React, { useEffect, useState, useRef } from "react";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Container from "@cloudscape-design/components/container";
import Table from "@cloudscape-design/components/table";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Alert from "@cloudscape-design/components/alert";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import Multiselect from "@cloudscape-design/components/multiselect";
import Toggle from "@cloudscape-design/components/toggle";
import Textarea from "@cloudscape-design/components/textarea";
import Badge from "@cloudscape-design/components/badge";
import { api, go } from "../api.js";
import { startPolling } from "../polling.js";
import StateBadge from "../components/StateBadge.jsx";
import ConfirmModal from "../components/ConfirmModal.jsx";
import { hiddenInUnified, addonPath, waitingDatabases } from "../install-state.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const KIND = { config: t("설정 후 다시 배포"), job: t("콘솔에서 실행"), guide: t("안내") };
const ENGINES = ["mysql", "postgresql", "sqlserver", "redis", "dynamodb"].map((value) => ({ value, label: value === "redis" ? "Redis / Valkey" : value }));

// addonId 가 있으면 그 애드온의 페이지, 없으면 애드온 목록(이름을 누르면 페이지로 간다). 카드 그리드는 쓰지 않는다.
export default function Addons({ notify, clearNotify, session, initialCluster, unified, addonId = "" }) {
  const [data, setData] = useState(null);
  const [clusters, setClusters] = useState([]);
  const [form, setForm] = useState({ clusters: [], harness_id: "", operation_mode: "report_only", ad_enabled: false, ad_image: "", ad_engines: ["mysql", "postgresql"], ad_cleanup: true, dr_enabled: false, dr_image: "" });
  const [confirm, setConfirm] = useState(null);   // {addon, action}
  const [project, setProject] = useState(session?.project);
  const [accountsText, setAccountsText] = useState("[]");
  const request = useRef(null);
  const [loading, setLoading] = useState(false);
  const received = (r) => {
    setData(r);
    const ad = r.settings?.["auto-discovery"] || {};
    const dr = r.settings?.["daily-reporting"] || {};
    setForm((f) => ({ ...f, clusters: f.clusters.length ? f.clusters : [initialCluster || r.installation?.cluster].filter(Boolean),
      ad_enabled: !!ad.enabled, ad_image: ad.image || r.discovery_image || "", ad_engines: ad.enabled_engines || ["mysql", "postgresql"],
      ad_cleanup: ad.auto_cleanup !== false,           // 저장한 적이 없으면 켜짐 (서버의 기본값과 같다)
      dr_enabled: !!dr.enabled, dr_image: dr.image || r.daily_reporting_image || "" }));
    setAccountsText(JSON.stringify(ad.accounts || [], null, 2));
    setLoading(false);
  };
  const load = () => {
    request.current?.();
    setLoading(true);
    request.current = startPolling({
      read: () => api("/api/addons" + (initialCluster ? `?cluster=${encodeURIComponent(initialCluster)}` : "")), onData: received,
      onRecovered: () => clearNotify("addon-connection"),
      onTransientError: () => notify("warning", t("애드온 상태에 다시 연결하는 중입니다. 현재 표시는 마지막으로 확인한 결과입니다."), { key: "addon-connection" }),
      onError: (error) => { setLoading(false); notify("error", error.message, { key: "addon-connection" }); },
      shouldContinue: () => false,
    });
  };
  useEffect(() => {
    load();
    api("/api/inventory/eks").then((r) => setClusters(r.clusters)).catch((e) => notify("error", t("클러스터 목록 조회 실패: {0}", [e.message])));
    api("/api/draft").then((r) => setProject(r.draft.project_name)).catch(() => {});
    return () => { request.current?.(); clearNotify("addon-connection"); };
  }, [initialCluster]);
  const run = (addon, action, extra = {}) => api(`/api/addons/${addon}/${action}`, { body: { ...form, ...extra } })
    .then((j) => go(`/jobs/${j.id}`)).catch((e) => notify("error", e.message));
  const saveAd = () => api("/api/addons/auto-discovery/settings", { body: { enabled: form.ad_enabled, image: form.ad_image, enabled_engines: form.ad_engines, auto_cleanup: form.ad_cleanup } })
    .then(() => { notify("success", t("저장했습니다. 이 화면의 ‘저장된 설정 적용’을 누르면 적용됩니다")); load(); }).catch((e) => notify("error", e.message));
  const saveDr = () => api("/api/addons/daily-reporting/settings", { body: { enabled: form.dr_enabled, image: form.dr_image } })
    .then(() => { notify("success", t("저장했습니다. '저장된 설정 적용'을 실행하면 반영됩니다")); load(); }).catch((e) => notify("error", e.message));
  const saveAccounts = () => {
    let accounts;
    try { accounts = JSON.parse(accountsText); } catch { notify("error", t("계정 목록을 올바른 JSON으로 입력하세요.")); return; }
    api("/api/addons/auto-discovery/settings", { body: { enabled: form.ad_enabled, image: form.ad_image, accounts } })
      .then(() => { notify("success", t("계정 설정을 저장했습니다. 조회 권한을 확인한 뒤 자동 발견 설정을 적용하세요.")); load(); })
      .catch((e) => notify("error", e.message));
  };
  const downloadTargetTemplate = () => api("/api/addons/multi-account/template").then((r) => {
    const url = URL.createObjectURL(new Blob([r.template], { type: "application/yaml" }));
    const link = document.createElement("a");
    link.href = url; link.download = "db-monitoring-target-role.yaml"; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    notify("success", t("현재 설치의 계정·실행 역할을 채운 템플릿을 받았습니다. 대상 계정의 CloudFormation에서 업로드하세요."));
  }).catch((e) => notify("error", e.message));
  const clusterOpts = clusters.map((c) => ({ value: c.name, label: c.name, description: `v${c.version} · ${c.status}`, tags: [c.oidc ? t("OIDC 있음") : t("OIDC 없음")] }));
  const cards = (data?.catalog || []).filter((a) => !hiddenInUnified(unified, a.id, data.status[a.id]?.installed));

  const body = (a) => {
    const st = data.status[a.id] || {};
    return (
      <SpaceBetween size="s">
        <Box>{a.summary}</Box>
        <Box variant="small" color="text-body-secondary">{a.how}</Box>
        {st.detail && <Box variant="small">{tx("상태: {0}", [st.detail])}</Box>}
        {st.last_job && <Box>
          <Button variant="inline-link" onClick={() => go(`/jobs/${st.last_job.id}`)}>{t("최근 작업 및 로그")}</Button>
          {" · "}<StateBadge state={st.last_job.status} />{" · "}
          {/* 끝난 작업은 작업 이름을 보여 준다. 마지막 단계 문구("… 검증 중...")가 "성공" 옆에 붙어 진행 중으로 읽혔다 */}
          <Box variant="small" display="inline">{st.last_job.result?.summary
            || (["running", "cancelling"].includes(st.last_job.status) ? st.last_job.step : "") || st.last_job.title}</Box>
        </Box>}
        {a.caution && <Alert type={a.id === "auto-discovery" ? "info" : "warning"}>{a.caution}</Alert>}
        {a.id === "auto-discovery" && st.waiting?.databases?.length > 0 && (() => {
          // 다른 계정(멀티 어카운트)의 DB는 계정 번호를 함께 보여 주고, 비밀을 어디에 만드는지도 따로 안내한다
          const waiting = waitingDatabases(st.waiting.databases, session?.identity?.account);
          return (
            <Alert type="warning" header={t("자격증명 비밀이 없어 수집하지 않는 DB {0}개", [st.waiting.databases.length])}>
              <Box>{waiting.labels.slice(0, 40).join(", ")}{waiting.labels.length > 40 ? " …" : ""}</Box>
              <Box variant="small">{tx("마지막 발견 실행 {0} 기준입니다. {1}다음 발견 실행에서 수집을 시작합니다.", [st.waiting.checked_at || "-", waiting.how])}</Box>
            </Alert>
          );
        })()}
        {a.id === "auto-discovery" && (
          <SpaceBetween size="xs">
            <Button onClick={() => run(a.id, "build-image")}>{t("이미지 자동 준비")}</Button>
            <Toggle checked={form.ad_enabled} onChange={({ detail }) => setForm({ ...form, ad_enabled: detail.checked })}>{t("켜기")}</Toggle>
            <Box variant="small">{t("끄거나 엔진 선택을 해제하면 해당 대상의 발견·설정 갱신을 중지합니다. 이미 설치된 수집기는 유지됩니다.")}</Box>
            <FormField label={t("발견할 DB 엔진")} description={t("DynamoDB는 테이블 목록을 발견합니다. 지표 수집은 기본 배포의 DynamoDB 및 CloudWatch 옵션에서 설정합니다.")}>
              <Multiselect options={ENGINES} selectedOptions={ENGINES.filter((o) => form.ad_engines.includes(o.value))}
                onChange={({ detail }) => setForm({ ...form, ad_engines: detail.selectedOptions.map((o) => o.value) })} />
            </FormField>
            <Toggle checked={form.ad_cleanup} onChange={({ detail }) => setForm({ ...form, ad_cleanup: detail.checked })}>{t("지워진 DB의 수집기 자동 정리")}</Toggle>
            <Box variant="small">{t("AWS에서 DB가 삭제된 것을 두 번 연속 확인하면 그 수집기를 지웁니다(자동 발견이 만든 수집기만). 끄면 지워진 DB의 수집기가 남아 \"연결 실패\"로 보입니다.")}</Box>
            <FormField label={t("이미지 (registry/repo@sha256:…)")}>
              <Input value={form.ad_image} onChange={({ detail }) => setForm({ ...form, ad_image: detail.value })} />
            </FormField>
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={saveAd}>{t("설정 저장")}</Button>
              <Button onClick={() => setConfirm({ addon: a.id, action: "apply" })}>{t("저장된 설정 적용")}</Button>
              <Button onClick={() => run(a.id, "run-now")}>{t("지금 발견 실행")}</Button>
            </SpaceBetween>
          </SpaceBetween>
        )}
        {a.id === "daily-reporting" && (
          <SpaceBetween size="xs">
            {st.unavailable && <Alert type="warning" header={t("통합 릴리스 전용")}>{st.unavailable}</Alert>}
            <Button disabled={!!st.unavailable} onClick={() => run(a.id, "build-image")}>{t("이미지 준비")}</Button>
            {/* 도구가 없어도 이미 켜 둔 설정은 끌 수 있어야 한다 */}
            <Toggle checked={form.dr_enabled} disabled={!!st.unavailable && !form.dr_enabled}
              onChange={({ detail }) => setForm({ ...form, dr_enabled: detail.checked })}>{t("켜기")}</Toggle>
            <Box variant="small">{t("끄면 수집기를 복제본 0개로 멈춥니다. 설정 ConfigMap·상태 PVC·S3 버킷·KMS 키·SNS 토픽은 남아 다시 켜면 이어서 수집합니다.")}</Box>
            <FormField label={t("이미지 (<계정>.dkr.ecr.<리전>.amazonaws.com/<프로젝트>/daily-reporting@sha256:…)")}
              description={t("'이미지 준비'가 끝나면 준비한 이미지가 채워집니다. 직접 입력할 때도 이 계정·리전 ECR <프로젝트>/daily-reporting 저장소의 digest만 쓸 수 있습니다(중앙 콘솔이 다른 이미지를 거부합니다).")}>
              <Input value={form.dr_image} onChange={({ detail }) => setForm({ ...form, dr_image: detail.value })} />
            </FormField>
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={saveDr}>{t("설정 저장")}</Button>
              <Button onClick={() => setConfirm({ addon: a.id, action: "apply" })}>{t("저장된 설정 적용")}</Button>
            </SpaceBetween>
          </SpaceBetween>
        )}
        {a.id === "app-signals" && (
          <SpaceBetween size="xs">
            <FormField label={t("설치할 EKS")} description={t("기본 설치의 EKS가 선택됩니다. 다른 EKS에 설치하려면 대상을 바꿉니다. 접근 준비 → 설치 → 앱 등록 순서로 진행합니다.")}>
              <Select options={clusterOpts} selectedOption={clusterOpts.find((o) => o.value === form.clusters[0]) || null}
                onChange={({ detail }) => go(addonPath(a.id, detail.selectedOption.value))} placeholder={t("클러스터 선택")} />
            </FormField>
            <SpaceBetween direction="horizontal" size="xs">
              <Button disabled={!form.clusters.length} onClick={() => setConfirm({ addon: a.id, action: "prepare-access" })}>{t("클러스터 접근 준비")}</Button>
              <Button disabled={!form.clusters.length} onClick={() => run(a.id, "dry-run")}>{t("계획 (dry-run)")}</Button>
              <Button disabled={!form.clusters.length} variant="primary" onClick={() => run(a.id, "deploy")}>{t("설치")}</Button>
              <Button disabled={form.clusters.length !== 1} onClick={() => go(`/apps?cluster=${encodeURIComponent(form.clusters[0])}`)}>{t("앱 등록")}</Button>
              <Button onClick={() => setConfirm({ addon: a.id, action: "cleanup" })}>{t("제거")}</Button>
            </SpaceBetween>
          </SpaceBetween>
        )}
        {a.id === "ai-agent" && (
          <SpaceBetween size="xs">
            <FormField label="HARNESS_ID (AgentCore Runtime ARN)">
              <Input value={form.harness_id} onChange={({ detail }) => setForm({ ...form, harness_id: detail.value })} placeholder="arn:aws:bedrock-agentcore:…:runtime/…" />
            </FormField>
            <FormField label={t("동작 모드")}>
              <Select selectedOption={{ value: form.operation_mode, label: form.operation_mode }}
                options={[{ value: "report_only", label: t("report_only — 보고만 (권장)") }, { value: "auto_execute", label: t("auto_execute — 정책에 따라 자동 조치") }]}
                onChange={({ detail }) => setForm({ ...form, operation_mode: detail.selectedOption.value })} />
            </FormField>
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="primary" onClick={() => run(a.id, "deploy")}>{t("배포")}</Button>
              <Button onClick={() => setConfirm({ addon: a.id, action: "cleanup" })}>{t("제거")}</Button>
            </SpaceBetween>
          </SpaceBetween>
        )}
        {a.id === "central-sync" && (
          <SpaceBetween direction="horizontal" size="xs">
            {a.actions.map((x) => <Button key={x.id} onClick={() => run(a.id, x.id)}>{x.label}</Button>)}
          </SpaceBetween>
        )}
        {a.id === "multi-account" && <SpaceBetween size="xs">
          <Button onClick={downloadTargetTemplate}>{t("대상 계정용 CF 템플릿 받기")}</Button>
          <FormField label={t("대상 계정 목록 (JSON)")} description={t('예: [{"account_id":"대상 12자리 계정 ID","role_arn":"대상 IAM 역할 ARN","regions":["ap-northeast-2"]}]. ExternalId 기본값은 db-monitoring-대상계정ID입니다. 해당 계정에서 수집하지 않을 DB는 "excluded_identifiers":["DB 식별자"]로 지정할 수 있습니다.')}>
            <Textarea value={accountsText} rows={6} onChange={({ detail }) => setAccountsText(detail.value)} />
          </FormField>
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={saveAccounts}>{t("계정 설정 저장")}</Button>
            <Button onClick={() => run(a.id, "verify")}>{t("조회 권한 확인")}</Button>
          </SpaceBetween>
        </SpaceBetween>}
        {a.kind === "config" && !["auto-discovery", "multi-account", "daily-reporting"].includes(a.id) && <SpaceBetween direction="horizontal" size="xs">
          <Button onClick={() => go("/wizard")}>{t("설치 마법사에서 설정")}</Button>
          <Button onClick={() => setConfirm({ addon: a.id, action: "apply" })}>{t("저장된 설정 적용")}</Button>
        </SpaceBetween>}
      </SpaceBetween>
    );
  };
  const lastJob = (st) => st?.last_job && <Box>
    <Button variant="inline-link" onClick={() => go(`/jobs/${st.last_job.id}`)}>{st.last_job.result?.summary || st.last_job.title}</Button>
    {" · "}<StateBadge state={st.last_job.status} />
  </Box>;
  const current = addonId ? cards.find((a) => a.id === addonId) : null;
  const refresh = <Button iconName="refresh" ariaLabel={t("새로고침")} loading={loading} onClick={load} />;
  return (
    <ContentLayout header={addonId
      ? <Header variant="h1" description={current ? t("애드온 · 기본 파이프라인 위에 골라서 켜는 확장 모듈") : undefined}
          actions={<SpaceBetween direction="horizontal" size="xs"><Button onClick={() => go(addonPath("", initialCluster))}>{t("애드온 목록")}</Button>{refresh}</SpaceBetween>}>
          {current?.name || t("애드온")}</Header>
      : <Header variant="h1" description={t("기본 파이프라인 위에 골라서 켜는 확장 모듈{0}. 이름을 누르거나 왼쪽 메뉴에서 애드온을 고르면 그 애드온의 화면이 열립니다", [data ? t(" {0}개", [cards.length]) : ""])} actions={refresh}>{t("애드온")}</Header>}>
      {addonId ? (
        !data ? <Container><Box color="text-body-secondary">{t("애드온 상태를 불러오는 중입니다.")}</Box></Container>
        : !current ? <Alert type="warning" header={t("이 콘솔에 없는 애드온입니다")} action={<Button onClick={() => go(addonPath("", initialCluster))}>{t("애드온 목록")}</Button>}>
            {t("주소의 애드온 이름을 확인하거나 애드온 목록에서 고르세요.")}</Alert>
        : <Container header={<Header variant="h2" actions={<StateBadge state={data.status[current.id]?.state} />}
            info={<Badge>{KIND[current.kind]}</Badge>}>{t("상태와 설정")}</Header>}>{body(current)}</Container>
      ) : (
        <Table variant="container" wrapLines loading={!data} loadingText={t("애드온 상태를 불러오는 중입니다.")} items={cards} trackBy="id"
          empty={t("표시할 애드온이 없습니다.")}
          columnDefinitions={[
            { id: "name", header: t("애드온"), width: 260, cell: (a) => <Link href={`#${unified ? "/installer" : ""}${addonPath(a.id, initialCluster)}`}
                onFollow={(e) => { e.preventDefault(); go(addonPath(a.id, initialCluster)); }}>{a.name}</Link> },
            { id: "kind", header: t("방식"), width: 170, cell: (a) => <Badge>{KIND[a.kind]}</Badge> },
            { id: "state", header: t("상태"), cell: (a) => <SpaceBetween size="xxs"><StateBadge state={data.status[a.id]?.state} />
                {data.status[a.id]?.detail && <Box variant="small">{data.status[a.id].detail}</Box>}</SpaceBetween> },
            { id: "job", header: t("최근 작업"), cell: (a) => lastJob(data.status[a.id]) || "-" },
          ]} />
      )}
      <ConfirmModal visible={!!confirm} title={confirm?.action === "cleanup" ? t("{0} 제거", [data?.catalog?.find((a) => a.id === confirm.addon)?.name || t("애드온")]) : confirm?.action === "apply" ? t("저장된 설정 적용") : t("클러스터 접근 준비")}
        project={project} actionLabel={confirm?.action === "cleanup" ? t("제거") : t("실행")}
        danger={confirm?.action === "cleanup" ? t("이 플랫폼이 만든 리소스(태그·표시 파일 확인)만 지웁니다.") :
          confirm?.action === "apply" ? t("저장된 마법사 설정 전체를 기존 기본 설치에 반영하고 수집을 검증합니다. 수집기 Pod가 순차 갱신될 수 있습니다.") :
          t("선택한 클러스터에 설치 호스트 역할의 앱 조회·수정 권한을 등록합니다. 같은 VPC의 사설 API에는 이 호스트 보안 그룹에서 오는 443 통신을 허용하고 IAM OIDC 공급자를 준비합니다.")}
        onCancel={() => setConfirm(null)} onConfirm={(p) => { const c = confirm; setConfirm(null); run(c.addon, c.action, { confirm: p }); }} />
    </ContentLayout>
  );
}
