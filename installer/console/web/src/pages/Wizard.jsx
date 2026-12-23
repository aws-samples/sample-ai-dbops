import React, { useEffect, useMemo, useState } from "react";
import Wizard from "@cloudscape-design/components/wizard";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import Multiselect from "@cloudscape-design/components/multiselect";
import Tiles from "@cloudscape-design/components/tiles";
import Toggle from "@cloudscape-design/components/toggle";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Badge from "@cloudscape-design/components/badge";
import Link from "@cloudscape-design/components/link";
import { api, go } from "../api.js";
import { clearFieldErrors } from "../field-errors.js";
import ConfirmModal from "../components/ConfirmModal.jsx";
import { baseInstalled } from "../install-state.js";
import { t, getLang } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const ENGINE_LABEL = { "aurora-mysql": "MySQL / Aurora MySQL", "aurora-postgresql": "PostgreSQL / Aurora PostgreSQL",
  sqlserver: "SQL Server", oracle: "Oracle", redis: "ElastiCache (Valkey/Redis)" };
const GRADES = [{ value: "gold", label: "gold — realtime + standard + deep" }, { value: "silver", label: "silver — realtime + standard" },
  { value: "bronze", label: "bronze — realtime" }, { value: "none", label: t("none — 기본·최소 수집") }];
const CW = [{ value: "off", label: t("off — 수집 안 함 (비용 0)") }, { value: "exclusive", label: t("exclusive — exporter가 못 주는 지표만 (권장)") },
  { value: "essential", label: t("essential — 엔진별 핵심만") }, { value: "full", label: t("full — 전체 (비용 큼)") }];
const opt = (list, v) => list.find((o) => o.value === v) || null;
export const monitorSecret = (db, secrets) => {
  if (db.engine === "redis" || db.username !== "monitor") return "";
  const id = db.id || db._id;
  return id ? secrets.find((secret) => secret.name === `db-monitoring/${id}/monitor`)?.arn || "" : "";
};
const NOWRAP = { whiteSpace: "nowrap" };
export const RESUME_KEY = "dbmon-wizard-resume";
const set = (obj, path, value) => {   // 불변 갱신: set(d, "eks.vpc_id", "vpc-1")
  const keys = path.split(".");
  const out = { ...obj };
  let cur = out;
  keys.slice(0, -1).forEach((k) => { cur[k] = { ...(cur[k] || {}) }; cur = cur[k]; });
  cur[keys[keys.length - 1]] = value;
  return out;
};

export default function InstallWizard({ notify, clearNotify, session }) {
  const [d, setD] = useState(null);
  const [errors, setErrors] = useState([]);
  // 검증(dry-run) 작업 화면의 "기본 배포 마법사로 돌아가기"는 검토 단계에서 다시 시작한다 (JobDetail이 표시를 남긴다)
  const [step, setStep] = useState(() => {
    const resume = sessionStorage.getItem(RESUME_KEY);
    sessionStorage.removeItem(RESUME_KEY);
    return resume === "review" ? 4 : 0;
  });
  const [net, setNet] = useState(null);
  const [clusters, setClusters] = useState(null);
  const [inv, setInv] = useState(null);
  const [secrets, setSecrets] = useState(null);
  const [groups, setGroups] = useState(null);
  const [yamlText, setYaml] = useState("");
  const [pre, setPre] = useState(null);
  const [confirmOpen, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [eksChoices, setEksChoices] = useState(null);
  const [choicesError, setChoicesError] = useState("");
  const [choicesRefresh, setChoicesRefresh] = useState(0);
  const choicesQuery = useMemo(() => {
    const q = new URLSearchParams({ vpc_id: d?.eks?.vpc_id || "" });
    [...(d?.eks?.subnet_ids || [])].sort().forEach((id) => q.append("subnet_id", id));
    return q.toString();
  }, [d?.eks?.vpc_id, d?.eks?.subnet_ids]);

  useEffect(() => {
    if (step !== 1 || d?.eks?.mode !== "create") return;
    let current = true;
    setEksChoices(null); setChoicesError("");
    api(`/api/inventory/eks-options?${choicesQuery}`).then((r) => {
      if (!current) return;
      setEksChoices(r);
      setD((x) => ({ ...x, eks: { ...x.eks,
        version: x.eks.version || r.versions.find((v) => v.default && v.status === "STANDARD_SUPPORT")?.version || "",
        node_instance_type: x.eks.node_instance_type || r.default_instance_type || "",
      } }));
      setErrors((items) => clearFieldErrors(items, "eks.version", "eks.node_instance_type"));
    }).catch((e) => { if (current) setChoicesError(e.message); });
    return () => { current = false; };
  }, [step, d?.eks?.mode, d?.aws_region, choicesQuery, choicesRefresh]);

  useEffect(() => {
    api("/api/draft").then((r) => {
      let x = r.draft;
      if (!x.aws_account_id && session?.identity) x = { ...x, aws_account_id: session.identity.account };
      if (!x.aws_region && session?.region) x = { ...x, aws_region: session.region };
      setD(x); setErrors(r.errors);
    }).catch((e) => notify("error", e.message));
  }, [session]);
  const loadNet = () => api("/api/inventory/network").then(setNet).catch((e) => notify("error", e.message));
  const loadClusters = () => api("/api/inventory/eks").then((r) => setClusters(r.clusters)).catch((e) => notify("error", e.message));
  const loadDbs = () => api("/api/inventory/databases").then(setInv).catch((e) => notify("error", e.message));
  const loadSecrets = () => api("/api/inventory/secrets").then((r) => setSecrets(r.secrets)).catch((e) => { setSecrets([]); notify("error", e.message); });
  useEffect(() => {
    if (!d) return;   // 초안을 받은 뒤에 실행한다 (검토 단계에서 시작하는 경우)
    if (step === 1 && !net) { loadNet(); loadClusters(); }
    if (step === 2 && !inv) { loadDbs(); loadSecrets(); }
    if (step === 3 && !groups) api("/api/inventory/groups").then(setGroups).catch((e) => setGroups({ enabled: null, groups: [], error: e.message }));
    if (step === 4) save(d).then(() => {
      api("/api/config.yaml").then((r) => setYaml(r.yaml));
      setPre(null);
      api("/api/preflight").then((r) => setPre(r.issues)).catch((e) => setPre([{ severity: "warning", message: e.message }]));
    });
  }, [step, Boolean(d)]);

  const save = (x) => api("/api/draft", { body: { draft: x } }).then((r) => { setErrors(r.errors); return r; });
  const clearEdited = (...paths) => {
    setErrors((items) => clearFieldErrors(items, ...paths));
    if (paths.some((path) => path === "eks" || path.startsWith("eks."))) clearNotify?.("wizard-eks-validation");
  };
  const upd = (path, v) => {
    setD((x) => set(x, path, v));
    clearEdited(path);
  };
  const errFor = (prefix) => errors.filter((e) => e.field === prefix || e.field.startsWith(prefix + ".") || e.field.startsWith(prefix + "["))
    .map((e) => e.message).join(" · ");

  const vpcOpts = (net?.vpcs || []).map((v) => ({ value: v.id, label: v.name ? `${v.name} (${v.id})` : v.id, description: v.cidr }));
  const subnetOpts = (net?.subnets || []).filter((s) => s.vpc_id === d?.eks?.vpc_id)
    .map((s) => ({ value: s.id, label: s.name || s.id, description: `${s.az} · ${s.cidr}`, tags: [s.kind === "private" ? t("프라이빗") : s.kind === "public" ? t("퍼블릭") : t("격리")],
      disabled: s.kind !== "private" }));
  const selected = d?.databases || [];
  const selectedKeys = new Set(selected.map((x) => x.endpoint));
  const secretOpts = (secrets || []).map((s) => ({ value: s.arn, label: s.name, description: s.description }));
  const sgOpts = (net?.security_groups || []).map((g) => ({ value: g.id, label: g.name, description: `${g.id} · ${g.vpc_id}` }));
  const versionOpts = (eksChoices?.versions || []).map((v) => ({
    value: v.version, label: v.version,
    description: v.status === "STANDARD_SUPPORT" ? t("표준 지원") : t("연장 지원 — 추가 지원 요금"),
    tags: v.default ? [t("AWS 기본 버전")] : [],
  }));
  const instanceOpts = (eksChoices?.instance_types || []).map((it) => ({
    value: it.type, label: it.type,
    description: t("{0} vCPU · {1} GiB 메모리 · {2}", [it.vcpu, it.memory_gib, it.architecture]),
    tags: it.burstable ? [t("버스터블 · CPU 크레딧 사용")] : [],
  }));
  const choiceStatus = choicesError ? "error" : eksChoices ? "finished" : "loading";
  const invalidVersion = eksChoices && !opt(versionOpts, d?.eks?.version);
  const invalidType = eksChoices && !opt(instanceOpts, d?.eks?.node_instance_type);

  const toggleDb = (items) => {
    const keep = selected.filter((x) => items.some((i) => i.endpoint === x.endpoint));
    const add = items.filter((i) => !selectedKeys.has(i.endpoint)).map((i) => ({
      engine: i.engine, name: i.suggested_name, endpoint: i.endpoint, port: i.port, username: i.engine === "redis" ? "" : "monitor",
      secret_arn: monitorSecret({ ...i, username: "monitor" }, secrets || []), grade: "", tls: !!i.tls, service_name: i.service_name || "", _id: i.id, _sgs: i.vpc_security_groups || [],
    }));
    const next = [...keep, ...add];
    // DB 보안 그룹은 고른 DB의 보안 그룹으로 미리 채운다(수정 가능)
    const sgs = [...new Set(next.flatMap((x) => x._sgs || []))];
    setD((x) => ({ ...set(x, "databases", next), network: { ...x.network, db_security_group_ids: sgs } }));
    clearEdited("databases", "network.db_security_group_ids");
  };
  const updDb = (i, k, v) => {
    setD((x) => set(x, "databases", x.databases.map((db, j) => (j === i ? { ...db, [k]: v } : db))));
    clearEdited(`databases[${i}].${k}`);
  };

  // 이 설정의 기본 설치가 이미 끝나 있으면 5단계의 버튼은 '변경 적용'이다: 애드온 카드의 '저장된 설정 적용'과 같은 작업을 여기서 바로 실행한다
  const installed = baseInstalled(session, d);
  const start = async (dry, confirm) => {
    setBusy(true);
    try {
      const r = await save(d);
      if (r?.errors?.length) { notify("error", t("설정을 먼저 고치세요")); return; }
      const job = await api("/api/deploy", { body: { dry_run: dry, confirm, language: getLang(), ...(installed && !dry ? { apply: true } : {}) } });
      go(`/jobs/${job.id}`);
    } catch (e) { notify("error", e.message); } finally { setBusy(false); }
  };

  if (!d) return <Box padding="l">{t("불러오는 중…")}</Box>;
  return (
    <>
      <Wizard
        i18nStrings={{ stepNumberLabel: (n) => t("{0}단계", [n]), collapsedStepsLabel: (n, total) => t("{0}단계 중 {1}단계", [total, n]),
          cancelButton: t("나가기"), previousButton: t("이전"), nextButton: t("다음"), submitButton: installed ? t("변경 적용") : t("배포"), optional: t("선택") }}
        activeStepIndex={step}
        isLoadingNextStep={busy}
        onNavigate={async ({ detail }) => {
          if (step === 1 && detail.requestedStepIndex > 1 && d.eks.mode === "create"
              && (!eksChoices || invalidVersion || invalidType || eksChoices.availability_zones.length < 2)) {
            notify("error", choicesError || t("버전·노드 타입과 서로 다른 가용 영역의 서브넷 2개 이상을 목록에서 선택하세요."),
              { key: "wizard-eks-validation" });
            return;
          }
          setBusy(true);
          try {
            const saved = await save(d);
            if (step === 1 && detail.requestedStepIndex > 1 && saved.errors?.some((e) => e.field.startsWith("eks."))) {
              notify("error", t("EKS 설정에 표시된 오류를 먼저 수정하세요."), { key: "wizard-eks-validation" });
              return;
            }
            clearNotify?.("wizard-eks-validation");
            setStep(detail.requestedStepIndex);
          }
          catch (e) { notify("error", e.message); }
          finally { setBusy(false); }
        }}
        onCancel={() => save(d).then(() => go("/overview")).catch((e) => notify("error", e.message))}
        onSubmit={() => setConfirm(true)}
        steps={[
          { title: t("기본 정보"), description: t("리소스 이름 앞부분과 배포할 계정·리전"),
            content: (
              <Container header={<Header variant="h2">{t("프로젝트")}</Header>}>
                <SpaceBetween size="m">
                  <FormField label={t("프로젝트 이름")} description={t("IAM 역할·AMP·AMG 이름 앞부분 (소문자·숫자·하이픈)")} errorText={errFor("project_name")}>
                    <Input value={d.project_name} onChange={({ detail }) => upd("project_name", detail.value)} />
                  </FormField>
                  <ColumnLayout columns={2}>
                    <FormField label={t("AWS 계정")} description={t("이 호스트의 자격 증명 기준")} errorText={errFor("aws_account_id")}>
                      <Input value={d.aws_account_id} readOnly={!!session?.public_entry} onChange={({ detail }) => upd("aws_account_id", detail.value)} />
                    </FormField>
                    <FormField label={t("리전")} errorText={errFor("aws_region")}>
                      <Input value={d.aws_region} readOnly={!!session?.public_entry} onChange={({ detail }) => upd("aws_region", detail.value)} />
                    </FormField>
                  </ColumnLayout>
                </SpaceBetween>
              </Container>
            ) },
          { title: t("EKS 클러스터"), description: t("수집기(Prometheus·exporter)를 띄울 클러스터"),
            content: (
              <SpaceBetween size="l">
                <Container header={<Header variant="h2" actions={d.eks.mode === "create"
                  ? <Button iconName="refresh" onClick={() => setChoicesRefresh((x) => x + 1)}>{t("선택 목록 새로고침")}</Button> : undefined}>{t("클러스터")}</Header>}>
                  <SpaceBetween size="m">
                    <Tiles value={d.eks.mode} onChange={({ detail }) => upd("eks.mode", detail.value)} items={[
                      { value: "create", label: t("새로 만들기"), description: t("eksctl로 기존 VPC의 프라이빗 서브넷에 만듭니다 (15~20분)") },
                      { value: "existing", label: t("기존 클러스터 사용"), description: t("이미 있는 EKS에 namespace db-monitoring으로 설치합니다") },
                    ]} />
                    {d.eks.mode === "existing" ? (
                      <FormField label={t("클러스터")} errorText={errFor("eks.cluster_name")}>
                        <Select statusType={clusters ? "finished" : "loading"} placeholder={t("클러스터 선택")}
                          selectedOption={d.eks.cluster_name ? { value: d.eks.cluster_name, label: d.eks.cluster_name } : null}
                          options={(clusters || []).map((c) => ({ value: c.name, label: c.name, description: `v${c.version} · ${c.status} · ${c.vpc_id}`,
                            tags: [c.oidc ? t("OIDC 있음") : t("OIDC 없음")] }))}
                          onChange={({ detail }) => {
                            const c = clusters.find((x) => x.name === detail.selectedOption.value);
                            setD((x) => ({ ...x, eks: { ...x.eks, cluster_name: c.name, version: c.version, vpc_id: c.vpc_id, subnet_ids: c.subnet_ids } }));
                            clearEdited("eks");
                          }} />
                      </FormField>
                    ) : (
                      <ColumnLayout columns={2}>
                        <FormField label={t("클러스터 이름")} errorText={errFor("eks.cluster_name")}>
                          <Input value={d.eks.cluster_name} onChange={({ detail }) => upd("eks.cluster_name", detail.value)} />
                        </FormField>
                        <FormField label={t("쿠버네티스 버전")} description={t("AWS 지원 버전에서 선택합니다. 표준 지원 버전을 권장합니다.")}
                          errorText={invalidVersion ? t("현재 값은 지원 목록에 없습니다. 버전을 다시 선택하세요.") : errFor("eks.version")}>
                          <Select options={versionOpts} statusType={choiceStatus} filteringType="auto"
                            loadingText={t("지원 버전 조회 중")} errorText={t("지원 버전을 불러오지 못했습니다.")}
                            recoveryText={t("다시 시도")} onLoadItems={() => { if (choicesError) setChoicesRefresh((x) => x + 1); }}
                            selectedOption={opt(versionOpts, d.eks.version) || (d.eks.version ? { value: d.eks.version, label: d.eks.version } : null)}
                            placeholder={t("쿠버네티스 버전 선택")} empty={t("지원 버전이 없습니다.")} filteringPlaceholder={t("버전 검색")} filteringResultsText={(n) => t("{0}개", [n])}
                            onChange={({ detail }) => upd("eks.version", detail.selectedOption.value)} />
                        </FormField>
                        <FormField label={t("노드 인스턴스 타입")}
                          description={t("x86_64 범용·컴퓨팅·메모리·버스터블 타입 중 2 vCPU·8 GiB 이상을 표시합니다. 서브넷을 선택하면 모든 선택 가용 영역에서 제공되는 타입으로 좁혀집니다.")}
                          errorText={invalidType ? t("이 조건에서 제공되지 않는 타입입니다. 목록에서 다시 선택하세요.") : errFor("eks.node_instance_type")}>
                          <Select options={instanceOpts} statusType={choiceStatus} filteringType="auto" virtualScroll
                            loadingText={t("노드 타입 조회 중")} errorText={t("노드 타입을 불러오지 못했습니다.")}
                            recoveryText={t("다시 시도")} onLoadItems={() => { if (choicesError) setChoicesRefresh((x) => x + 1); }}
                            selectedOption={opt(instanceOpts, d.eks.node_instance_type) || (d.eks.node_instance_type ? { value: d.eks.node_instance_type, label: d.eks.node_instance_type } : null)}
                            placeholder={t("노드 인스턴스 타입 선택")} empty={t("조건에 맞는 타입이 없습니다.")} filteringPlaceholder={t("타입·CPU·메모리 검색")} filteringResultsText={(n) => t("{0}개", [n])}
                            onChange={({ detail }) => upd("eks.node_instance_type", detail.selectedOption.value)} />
                        </FormField>
                        <FormField label={t("노드 수 (최소 / 기본 / 최대)")} description={t("1 이상의 정수로 입력합니다. 최소 ≤ 기본 ≤ 최대여야 합니다.")}
                          errorText={errFor("eks.node_min") || errFor("eks.node_count") || errFor("eks.node_max")}>
                          {/* 세 칸을 항상 한 줄에 둔다. 가로 SpaceBetween은 좁은 화면에서 세로로 쌓여 "최소 / 기본 / 최대" 순서를 읽을 수 없었다 */}
                          <div style={{ display: "grid", gridTemplateColumns: "repeat(3, minmax(0, 1fr))", gap: "8px" }}>
                            {["node_min", "node_count", "node_max"].map((k) => (
                              <Input key={k} type="number" ariaLabel={{ node_min: t("최소 노드 수"), node_count: t("기본 노드 수"), node_max: t("최대 노드 수") }[k]}
                                value={String(d.eks[k])} onChange={({ detail }) => upd(`eks.${k}`, detail.value)} />
                            ))}
                          </div>
                        </FormField>
                      </ColumnLayout>
                    )}
                    {d.eks.mode === "create" && choicesError && <Alert type="error" header={t("AWS 선택 목록을 확인하지 못했습니다")}>{tx("{0} 위의 선택 목록 새로고침을 눌러 다시 시도하세요.", [choicesError])}</Alert>}
                    {d.eks.mode === "create" && clusters?.some((c) => c.name === d.eks.cluster_name)
                      && <Alert type="info">{t("같은 이름의 EKS가 이미 있습니다. 재배포로 버전·노드 타입·노드 수를 변경할 수 없습니다. 현재 EKS를 유지하려면 기존 생성 값을 그대로 사용하거나 “기존 클러스터 사용”을 선택하세요.")}</Alert>}
                    {d.eks.mode === "create" && eksChoices && <Box color="text-body-secondary">
                      {tx("{0} · {1}. 제공 여부를 확인한 목록이며 실제 실행 시점의 EC2 용량·할당량까지 보장하지는 않습니다.", [eksChoices.region, eksChoices.availability_zones.length ? eksChoices.availability_zones.join(", ") : t("서브넷 선택 전: 리전 기준")])}
                    </Box>}
                    {d.eks.mode === "create" && eksChoices?.versions.find((v) => v.version === d.eks.version)?.status === "EXTENDED_SUPPORT"
                      && <Alert type="warning">{t("연장 지원 버전은 추가 EKS 지원 요금이 발생합니다. 새 설치는 표준 지원 버전을 선택하는 것을 권장합니다.")}</Alert>}
                  </SpaceBetween>
                </Container>
                {d.eks.mode === "create" && (
                  <Container header={<Header variant="h2" description={t("수집기를 설치할 VPC를 고르세요. NAT로 외부에 연결되고 서로 다른 가용 영역에 있는 프라이빗 서브넷이 2개 이상 필요합니다.")}
                    actions={<Button iconName="refresh" onClick={loadNet} />}>{t("네트워크")}</Header>}>
                    <SpaceBetween size="m">
                      <FormField label="VPC" errorText={errFor("eks.vpc_id")}>
                        <Select statusType={net ? "finished" : "loading"} options={vpcOpts} selectedOption={opt(vpcOpts, d.eks.vpc_id)}
                          onChange={({ detail }) => {
                            setD((x) => ({ ...x, eks: { ...x.eks, vpc_id: detail.selectedOption.value, subnet_ids: [] } }));
                            clearEdited("eks.vpc_id", "eks.subnet_ids");
                          }} placeholder={t("VPC 선택")} />
                      </FormField>
                      <FormField label={t("서브넷")} errorText={errFor("eks.subnet_ids")}>
                        <Multiselect options={subnetOpts} selectedOptions={subnetOpts.filter((o) => d.eks.subnet_ids.includes(o.value))}
                          onChange={({ detail }) => upd("eks.subnet_ids", detail.selectedOptions.map((o) => o.value))} placeholder={t("프라이빗 서브넷 선택")} />
                      </FormField>
                    </SpaceBetween>
                  </Container>
                )}
              </SpaceBetween>
            ) },
          { title: t("모니터링할 DB"), description: t("계정에서 찾은 DB 중 고르고, 모니터링 계정의 암호를 지정합니다"),
            content: (
              <SpaceBetween size="l">
                {inv?.errors?.length > 0 && <Alert type="warning">{inv.errors.join(" / ")}</Alert>}
                <Table
                  header={<Header variant="h2" counter={inv ? `(${selected.length}/${inv.databases.length})` : ""}
                    description={t("RDS·Aurora(클러스터는 writer 엔드포인트), ElastiCache. DynamoDB는 아래 스위치")}
                    actions={<Button iconName="refresh" onClick={() => { setSecrets(null); loadDbs(); loadSecrets(); }} />}>{t("발견한 DB")}</Header>}
                  loading={!inv || !secrets} selectionType="multi" trackBy="endpoint" wrapLines
                  items={secrets ? inv?.databases || [] : []}
                  selectedItems={secrets ? (inv?.databases || []).filter((i) => selectedKeys.has(i.endpoint)) : []}
                  onSelectionChange={({ detail }) => toggleDb(detail.selectedItems)}
                  empty={t("이 리전에서 DB를 찾지 못했습니다")}
                  columnDefinitions={[
                    { id: "id", header: t("식별자"), cell: (i) => i.id, minWidth: 150 },   // 영어 머리글("Identifier")과 식별자가 낱말 중간에서 꺾이지 않게
                    { id: "engine", header: t("엔진"), cell: (i) => `${ENGINE_LABEL[i.engine]} ${i.engine_version || ""}` },
                    // 짧은 값은 줄바꿈하지 않는다. wrapLines 표는 좁아지면 "availa/ble", "TL/S"처럼 낱말 중간에서 끊는다
                    { id: "kind", header: t("유형"), cell: (i) => <span style={NOWRAP}>{i.kind === "rds-cluster" ? t("클러스터 ({0}대)", [i.members]) : i.kind === "elasticache" ? (i.cluster_mode ? t("클러스터 모드") : t("복제 그룹")) : t("인스턴스")}</span> },
                    { id: "status", header: t("상태"), cell: (i) => <span style={NOWRAP}>{i.status}</span> },
                    { id: "flags", header: "", minWidth: 96, cell: (i) => (i.engine === "redis" ? <span style={NOWRAP}><SpaceBetween direction="horizontal" size="xxs">{i.tls && <Badge>TLS</Badge>}{i.auth && <Badge>AUTH</Badge>}</SpaceBetween></span> : null) },
                  ]}
                />
                <Container>
                  <Toggle checked={!!d.dynamodb} onChange={({ detail }) => upd("dynamodb", detail.checked)}>
                    {tx("DynamoDB 포함 — 이 리전의 테이블 {0} 전체를 CloudWatch 지표로 (CloudWatch 수집 모드를 켜야 함)", [inv ? t("{0}개", [inv.dynamodb_tables]) : ""])}
                  </Toggle>
                </Container>
                {selected.map((db, i) => (
                  <Container key={db.endpoint} header={<Header variant="h3" description={db.endpoint}>{ENGINE_LABEL[db.engine]} · {db._id || db.name}</Header>}>
                    <ColumnLayout columns={db.engine === "redis" ? 3 : 4}>
                      <FormField label={t("이름")} description={t("대시보드·지표의 db_instance")} errorText={errFor(`databases[${i}].name`)}>
                        <Input value={db.name} onChange={({ detail }) => updDb(i, "name", detail.value)} />
                      </FormField>
                      {db.engine !== "redis" && (
                        <FormField label={t("모니터링 계정")} errorText={errFor(`databases[${i}].username`)}>
                          <Input value={db.username} onChange={({ detail }) => updDb(i, "username", detail.value)} />
                        </FormField>
                      )}
                      <FormField label={db.engine === "redis" ? t("AUTH 토큰 비밀 (선택)") : t("암호 비밀")} errorText={errFor(`databases[${i}].secret_arn`)}
                        description={<>{t("암호 문자열 또는 password 필드가 있는 JSON. 없으면")} <Link onFollow={() => save(d).then(() => go("/accounts"))}>{t("모니터링 계정 만들기")}</Link></>}>
                        <Select statusType={secrets ? "finished" : "loading"} filteringType="auto" options={secretOpts}
                          selectedOption={opt(secretOpts, db.secret_arn)} placeholder={t("Secrets Manager에서 선택")}
                          onChange={({ detail }) => updDb(i, "secret_arn", detail.selectedOption.value)} />
                      </FormField>
                      {db.engine === "sqlserver" && (
                        <FormField label={t("대상 DB(선택)")} description={t("비우면 로그인 기본 DB를 사용합니다. 영문·숫자·_ . - 만, 첫 글자는 영문·숫자·_, 128자 이내.")}
                          errorText={errFor(`databases[${i}].database`)}>
                          <Input value={db.database || ""} onChange={({ detail }) => updDb(i, "database", detail.value)} />
                        </FormField>
                      )}
                      <FormField label={t("등급")} description={t("비우면 기본 등급")}>
                        <Select options={[{ value: "", label: t("기본 등급") }, ...GRADES]} selectedOption={opt([{ value: "", label: t("기본 등급") }, ...GRADES], db.grade || "")}
                          onChange={({ detail }) => updDb(i, "grade", detail.selectedOption.value)} />
                      </FormField>
                    </ColumnLayout>
                  </Container>
                ))}
                {errFor("databases") && selected.length === 0 && !d.dynamodb && <Alert type="info">{errFor("databases")}</Alert>}
              </SpaceBetween>
            ) },
          { title: t("네트워크 · 옵션"), description: t("EKS에서 DB로 가는 경로, 수집 방식, 알림"),
            content: (
              <SpaceBetween size="l">
                <Container header={<Header variant="h2" description={t("설치 과정에서 이 보안 그룹들에 EKS 클러스터의 DB 포트 접근을 허용합니다")}>{t("DB 접근")}</Header>}>
                  <SpaceBetween size="m">
                    <FormField label={t("DB 보안 그룹")} description={t("고른 DB의 보안 그룹으로 미리 채웠습니다")}>
                      <Multiselect filteringType="auto" options={sgOpts} selectedOptions={sgOpts.filter((o) => (d.network.db_security_group_ids || []).includes(o.value))}
                        onChange={({ detail }) => upd("network.db_security_group_ids", detail.selectedOptions.map((o) => o.value))} />
                    </FormField>
                    <Toggle checked={!!d.network.create_vpc_peering} onChange={({ detail }) => upd("network.create_vpc_peering", detail.checked)}>
                      {t("DB가 다른 VPC에 있음 — VPC 피어링 만들기 (같은 계정, 양쪽 라우트 테이블 전체에 경로 추가)")}
                    </Toggle>
                    {d.network.create_vpc_peering && (
                      <FormField label="DB VPC">
                        <Multiselect options={vpcOpts} selectedOptions={vpcOpts.filter((o) => (d.network.db_vpc_ids || []).includes(o.value))}
                          onChange={({ detail }) => upd("network.db_vpc_ids", detail.selectedOptions.map((o) => o.value))} />
                      </FormField>
                    )}
                  </SpaceBetween>
                </Container>
                <Container header={<Header variant="h2" description={t("수집한 지표를 저장하고, 알림을 보내고, 대시보드를 보여 줄 곳")}>{t("지표 백엔드")}</Header>}>
                  <SpaceBetween size="m">
                    <Tiles value={d.backend?.type || "eks"} onChange={({ detail }) => upd("backend.type", detail.value)} items={[
                      { value: "eks", label: t("EKS 안에서 (기본)"), description: t("Prometheus(PV에 보관) + Alertmanager → SNS + Grafana를 같은 EKS에. AMP·AMG·IAM Identity Center 불필요, 외부 노출 없음(포트 포워딩으로 접속)") },
                      { value: "managed", label: t("AWS 관리형 (AMP + AMG)"), description: t("Prometheus는 AMP로 보내고 대시보드는 AMG. 저장·확장은 AWS가, AMG는 IAM Identity Center 필요") },
                    ]} />
                    {(d.backend?.type || "eks") === "eks" && (
                      <ColumnLayout columns={2}>
                        <FormField label={t("보관 기간")} description={t("예: 15d, 30d")} errorText={errFor("backend.retention")}>
                          <Input value={d.backend?.retention || "15d"} onChange={({ detail }) => upd("backend.retention", detail.value)} />
                        </FormField>
                        <FormField label={t("Prometheus 디스크 (gp3 PV)")} description={t("DB 수·보관 기간에 맞게 (15일·DB 수 개 기준 100Gi)")} errorText={errFor("backend.prometheus_storage")}>
                          <Input value={d.backend?.prometheus_storage || "100Gi"} onChange={({ detail }) => upd("backend.prometheus_storage", detail.value)} />
                        </FormField>
                      </ColumnLayout>
                    )}
                    {(d.backend?.type || "eks") === "eks" && (
                      <FormField label={t("AI 장애 대응용 지표 미러 (Amazon Managed Service for Prometheus)")} errorText={errFor("backend.amp_mirror")}
                        description={<>{t("AI 조사와 임계치 자동 분석은 지표를 AMP에서 읽습니다. 켜면 이 EKS의 Prometheus가 DB 지표를 AMP 워크스페이스로도 보냅니다.")}<br />{t("AMP 수집·저장 요금이 추가됩니다. 보관·알림·Grafana는 EKS 그대로입니다.")}</>}>
                        <Toggle checked={d.backend?.amp_mirror === true} onChange={({ detail }) => upd("backend.amp_mirror", detail.checked)}>
                          {d.backend?.amp_mirror === true ? t("켬 — 배포가 끝나면 설치 개요에 워크스페이스 ID가 표시됩니다") : t("끔 — AI 장애 대응의 지표 근거가 비어 있게 됩니다")}
                        </Toggle>
                      </FormField>
                    )}
                  </SpaceBetween>
                </Container>
                <Container header={<Header variant="h2">{t("수집")}</Header>}>
                  <ColumnLayout columns={2}>
                    <FormField label="Exporter HA" description={t("DB마다 exporter 2개를 다른 노드에 배치하고 Prometheus 규칙으로 지표를 합칩니다.")} errorText={errFor("monitoring.default_replicas")}>
                      <Toggle checked={d.monitoring.exporter_ha} onChange={({ detail }) => upd("monitoring.exporter_ha", detail.checked)}>{t("켜기 (권장)")}</Toggle>
                    </FormField>
                    <FormField label={t("기본 커스텀 메트릭 등급")} errorText={errFor("monitoring.default_grade")}
                      description={t("none도 기본 지표 수집을 유지합니다. MySQL·SQL Server는 최소 실시간 SQL 수집기를 유지하며, PostgreSQL은 기본 쿼리를 사용합니다.")}>
                      <Select options={GRADES} selectedOption={opt(GRADES, d.monitoring.default_grade)} onChange={({ detail }) => upd("monitoring.default_grade", detail.selectedOption.value)} />
                    </FormField>
                    <FormField label={t("CloudWatch 지표 수집 (YACE)")} errorText={errFor("monitoring.cloudwatch_mode")}>
                      <Select options={CW} selectedOption={opt(CW, d.monitoring.cloudwatch_mode)} onChange={({ detail }) => upd("monitoring.cloudwatch_mode", detail.selectedOption.value)} />
                    </FormField>
                  </ColumnLayout>
                </Container>
                <Container header={<Header variant="h2">{t("알림 · 대시보드 권한")}</Header>}>
                  <SpaceBetween size="m">
                    <Toggle checked={d.alerting.enabled} onChange={({ detail }) => upd("alerting.enabled", detail.checked)}>{t("알림 (Prometheus 규칙 → Alertmanager → SNS)")}</Toggle>
                    <FormField label={t("알림 이메일")} description={t("한 줄에 하나. 구독 확인 메일을 받아 승인해야 합니다")} errorText={errFor("alerting")}>
                      <Textarea value={(d.alerting.email_endpoints || []).join("\n")} rows={3}
                        onChange={({ detail }) => upd("alerting.email_endpoints", detail.value.split(/[\n,]/).map((s) => s.trim()).filter(Boolean))} />
                    </FormField>
                    {(d.backend?.type || "eks") === "managed" && groups?.error && <Alert type="error">{groups.error}</Alert>}
                    {(d.backend?.type || "eks") === "managed" && groups && !groups.error && !groups.enabled && <Alert type="error">{t("AMP + AMG를 설치하려면 이 계정에 IAM Identity Center를 구성하고 관리자 그룹을 선택해야 합니다.")}</Alert>}
                    {(d.backend?.type || "eks") === "managed" && groups?.enabled && !groups.error && (
                      <ColumnLayout columns={3}>
                        {[["admin_groups", t("관리자")], ["editor_groups", t("편집자")], ["viewer_groups", t("뷰어")]].map(([k, label]) => {
                          const o = groups.groups.map((g) => ({ value: g.id, label: g.name || g.id }));
                          return (
                            <FormField key={k} label={t("그라파나 {0} 그룹", [label])} errorText={errFor(`grafana.${k}`)}
                              description={k === "admin_groups" ? t("AMG에 로그인할 사용자가 속한 그룹을 하나 이상 선택하세요") : t("선택 사항")}>
                              <Multiselect options={o} selectedOptions={o.filter((x) => (d.grafana[k] || []).includes(x.value))}
                                onChange={({ detail }) => upd(`grafana.${k}`, detail.selectedOptions.map((x) => x.value))} />
                            </FormField>
                          );
                        })}
                      </ColumnLayout>
                    )}
                  </SpaceBetween>
                </Container>
              </SpaceBetween>
            ) },
          { title: installed ? t("검토 및 변경 적용") : t("검토 및 배포"),
            description: installed ? t("바뀐 설정을 확인하고 지금 설치에 적용하세요") : t("배포 설정을 확인하고 먼저 검증하세요"),
            content: (
              <SpaceBetween size="l">
                {errors.length > 0 ? (
                  <Alert type="error" header={t("고칠 것 {0}개", [errors.length])}>
                    <ul>{errors.map((e) => <li key={e.field + e.message}><b>{e.field}</b>: {e.message}</li>)}</ul>
                  </Alert>
                ) : (
                  <Alert type="success" header={t("설정 완료")} action={<Button loading={busy} onClick={() => start(true)}>{t("배포 설정 검증")}</Button>}>
                    {tx("{0} DB {1}개{2}.", [installed ? t("이미 설치된 {0}(EKS {1})에 이 설정을 다시 반영합니다. 아래 '변경 적용'을 누르면 수집기를 새 설정으로 바꾸고 DB 연결과 지표를 다시 검사합니다.", [d.project_name, d.eks.cluster_name])
                      : d.eks.mode === "existing" ? t("기존 클러스터 {0}에 설치합니다.", [d.eks.cluster_name])
                      : session?.eks?.name === d.eks.cluster_name && session?.eks?.status === "ACTIVE" && session?.eks_owned
                        ? t("앞선 배포가 만든 EKS {0}을 그대로 쓰고 나머지를 다시 적용합니다.", [d.eks.cluster_name])
                        : t("EKS {0}부터 만듭니다. 전체 22~25분쯤(그중 EKS 클러스터 만들기 15~20분) 걸립니다.", [d.eks.cluster_name]), selected.length, d.dynamodb ? " + DynamoDB" : ""])}
                  </Alert>
                )}
                {pre === null && <Alert type="info">{t("배포 전 확인 중… (기존 클러스터 접근·충돌)")}</Alert>}
                {(pre || []).map((i) => <Alert key={i.message} type={i.severity === "error" ? "error" : "warning"} header={t("배포 전 확인")}>{i.message}</Alert>)}
                <Container header={<Header variant="h2" description={t("배포할 설정을 확인하세요")}>{t("배포 설정")}</Header>}>
                  <pre className="yaml">{yamlText || (errors.length ? t("설정 오류를 먼저 고치세요") : t("만드는 중…"))}</pre>
                </Container>
              </SpaceBetween>
            ) },
        ]}
      />
      <ConfirmModal visible={confirmOpen} title={installed ? t("변경 적용") : t("기본 배포 실행")} project={d.project_name} actionLabel={installed ? t("적용") : t("배포")}
        danger={installed ? t("저장된 마법사 설정 전체를 기존 기본 설치에 반영하고 수집을 검증합니다. 수집기 Pod가 순차 갱신될 수 있습니다.")
          : t("AWS 리소스(EKS·{0}·IAM 역할·보안 그룹 규칙)를 만들고 요금이 발생합니다.", [d.backend?.type === "managed" ? "AMP·AMG" : d.backend?.amp_mirror === true ? t("Prometheus·Grafana·AMP 지표 미러") : "Prometheus·Grafana"])}
        onCancel={() => setConfirm(false)} onConfirm={(p) => { setConfirm(false); start(false, p); }}>
        {/* 같은 이름의 EKS 가 이미 있으면 (이 마법사로 만든 설치에 다시 배포) "새로 만듦" 이 아니다: 있는 클러스터에 이어서 설치한다 */}
        <Box>{tx("DB {0}개{1} · 클러스터 {2} ({3})", [selected.length, d.dynamodb ? " + DynamoDB" : "", d.eks.cluster_name, installed ? t("설치돼 있음 · 바뀐 설정만 다시 반영")
          : d.eks.mode === "existing" ? t("기존")
          : clusters?.some((c) => c.name === d.eks.cluster_name) ? t("이미 있음 · 그대로 이어서 설치") : t("새로 만듦")])}</Box>
      </ConfirmModal>
    </>
  );
}
