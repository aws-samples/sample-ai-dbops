import React, { useEffect, useState } from "react";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Container from "@cloudscape-design/components/container";
import SpaceBetween from "@cloudscape-design/components/space-between";
import FormField from "@cloudscape-design/components/form-field";
import Select from "@cloudscape-design/components/select";
import Table from "@cloudscape-design/components/table";
import Button from "@cloudscape-design/components/button";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Modal from "@cloudscape-design/components/modal";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import StateBadge from "../components/StateBadge.jsx";
import { api, go, inUnifiedConsole } from "../api.js";
import { startPolling } from "../polling.js";
import { t, getLang } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const LANGS = [{ value: "", label: t("계측 해제") }, { value: "java", label: "Java" }, { value: "python", label: "Python" },
  { value: "nodejs", label: "Node.js" }, { value: "dotnet", label: ".NET" }];

// 고객 앱(Deployment 등)에 Application Signals 계측 주석을 붙이거나 뗀다. Pod 템플릿이 바뀌어 롤링 재시작된다
const NOWRAP = { whiteSpace: "nowrap" };

export default function Apps({ notify, initialCluster }) {
  const [clusters, setClusters] = useState(null);
  const [cluster, setCluster] = useState("");
  const [rows, setRows] = useState(null);
  const [pending, setPending] = useState({});
  const [addon, setAddon] = useState(null);
  const [services, setServices] = useState([]);
  const [jobs, setJobs] = useState([]);
  const [errors, setErrors] = useState({});
  const [servicesLoading, setServicesLoading] = useState(false);
  const [ask, setAsk] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  const [projectCluster, setProjectCluster] = useState("");
  const requests = React.useRef([]);
  const generation = React.useRef(0);
  const stop = () => { generation.current += 1; requests.current.forEach((cancel) => cancel()); requests.current = []; };
  const load = (c) => {
    stop();
    const requestId = generation.current;
    setRows(null); setPending({}); setAddon(null); setServices([]); setJobs([]); setErrors({}); setServicesLoading(true);
    const read = (part, path, onData) => requests.current.push(startPolling({
      read: () => api(path),
      onData: (r) => { if (generation.current === requestId) onData(r); },
      onRecovered: () => setErrors((v) => { const next = { ...v }; delete next[part]; return next; }),
      onTransientError: () => setErrors((v) => ({ ...v, [part]: t("연결을 복구하고 있습니다. 잠시 기다려 주세요.") })),
      onError: (e) => {
        if (generation.current !== requestId) return;
        setErrors((v) => ({ ...v, [part]: e.message }));
        if (part === "workloads") setRows([]);
        if (part === "services") setServicesLoading(false);
      }, shouldContinue: () => false,
    }));
    read("addon", `/api/apps/${c}/state`, setAddon);
    read("workloads", `/api/apps/${c}/workloads`, (r) => { setRows(r.workloads); setJobs(r.jobs || []); });
    read("services", "/api/appsignals/services", (r) => {
      setServices(r.services.filter((s) => s.environment?.startsWith(`eks:${c}/`))); setServicesLoading(false);
    });
  };
  useEffect(() => {
    let active = true;
    const cancel = startPolling({
      read: () => api("/api/apps/clusters"),
      onData: (r) => {
        if (!active) return;
        setClusters(r.clusters); setProjectCluster(r.default_cluster || "");
        const selected = initialCluster || r.default_cluster || r.clusters[0]?.name || "";
        if (selected) { setCluster(selected); load(selected); }
      },
      onError: (e) => { setClusters([]); setErrors({ clusters: e.message }); },
      shouldContinue: () => false,
    });
    return () => { active = false; cancel(); stop(); };
  }, [initialCluster]);
  const installed = addon?.state === "ready";
  const apply = async (w, lang) => {
    setSubmitting(true);
    try {
      const job = await api(`/api/apps/${cluster}/instrument`, { body: { kind: w.kind, namespace: w.namespace, name: w.name, language: lang } });
      go(`/jobs/${job.id}`);
    } catch (e) { setErrors((v) => ({ ...v, apply: e.message })); }
    finally { setSubmitting(false); }
  };
  const key = (w) => `${w.kind}/${w.namespace}/${w.name}`;
  const opts = (clusters || []).map((c) => ({ value: c.name, label: c.name,
    description: `${c.name === projectCluster ? t("이 콘솔의 기본 설치 · ") : t("다른 EKS · ")}v${c.version} · ${c.status}` }));
  return (
    <ContentLayout header={<Header variant="h1" description={t("계측할 워크로드에 언어를 지정하면 add-on이 ADOT SDK를 주입합니다. 앱 코드는 바꾸지 않습니다")}>{t("앱 등록 (Application Signals)")}</Header>}>
      <SpaceBetween size="l">
        <Container>
          <FormField label={t("앱을 등록할 EKS")} description={t("기본 설치의 EKS가 자동 선택됩니다. 이 페이지는 선택한 EKS에 이미 배포된 앱을 계측합니다.")}>
            <Select statusType={clusters ? "finished" : "loading"} options={opts} selectedOption={opts.find((o) => o.value === cluster) || null}
              onChange={({ detail }) => go(`/apps?cluster=${encodeURIComponent(detail.selectedOption.value)}`)} placeholder={t("클러스터 선택")} />
          </FormField>
        </Container>
        {cluster && addon && !installed && <Alert type="warning" header={t("Application Signals 설치 상태를 확인하세요")}
          action={<Button onClick={() => go(`/addons?cluster=${encodeURIComponent(cluster)}`)}>{t("이 EKS에 애드온 설치")}</Button>}>
          {tx("{0}: {1}. {2} 먼저 이 EKS에 Application Signals를 설치한 뒤 앱을 등록합니다.", [cluster, addon.status, (addon.issues || []).join(" ")])}
        </Alert>}
        {cluster && !addon && !errors.addon && <Alert type="info">{t("선택한 EKS의 Application Signals 준비 상태를 확인하고 있습니다.")}</Alert>}
        {cluster && installed && <Alert type="success">{tx("{0}: Application Signals 준비 완료. 아래에서 앱의 언어를 선택하고 등록합니다.", [cluster])}</Alert>}
        {Object.entries(errors).map(([k, message]) => <Alert key={k} type="error"
          header={{ clusters: t("EKS 목록 조회 실패"), workloads: t("워크로드 조회 실패"), services: t("서비스 조회 실패"), addon: t("애드온 상태 조회 실패"), apply: t("등록 요청 실패") }[k]}>
          {message}
          {k === "workloads" && <Box>{t("애드온 화면에서 클러스터 접근 준비를 실행한 뒤 다시 조회합니다.")}</Box>}
        </Alert>)}
        {cluster && (
          <Table
            header={<Header variant="h2" counter={rows ? `(${rows.length})` : ""} description={t("시스템·모니터링 네임스페이스를 제외한 앱입니다. 앱 이미지에 맞는 언어를 선택합니다.")}
              actions={<Button iconName="refresh" onClick={() => load(cluster)}>{t("모두 새로고침")}</Button>}>{t("워크로드")}</Header>}
            loading={!rows} items={rows || []} wrapLines
            // 좁은 화면에서 표가 가로로 넘치더라도 마지막 열(등록 버튼)은 항상 보이게 고정한다
            stickyColumns={{ last: 1 }}
            empty={errors.workloads ? t("조회할 수 없습니다. 위 오류를 확인하세요.") : t("{0}에 등록할 앱이 없습니다. 기본 설치는 모니터링 구성만 만듭니다. 이 EKS에 앱의 Deployment·StatefulSet·DaemonSet을 먼저 배포하거나, 앱이 있는 다른 EKS를 선택하세요.", [cluster])}
            columnDefinitions={[
              // 열마다 최소 너비를 준다. 없으면 좁은 화면에서 "계측 설정"·"python"·버튼 글자가 한 글자씩 세로로 쌓인다 (표는 가로로 스크롤된다)
              { id: "ns", header: t("네임스페이스"), minWidth: 105, cell: (w) => w.namespace },
              { id: "name", header: t("이름"), minWidth: 120, cell: (w) => w.name },
              { id: "kind", header: t("종류"), minWidth: 105, cell: (w) => <span style={NOWRAP}>{w.kind}</span> },
              { id: "image", header: t("앱 이미지"), minWidth: 170, cell: (w) => <div style={{ maxWidth: getLang() === "en" ? "170px" : "260px", overflowWrap: "anywhere" }}>{w.images?.join(", ") || "-"}</div> },
              { id: "ready", header: t("준비"), minWidth: 76, cell: (w) => <span style={NOWRAP}>{`${w.ready}/${w.desired}`}</span> },
              { id: "now", header: t("계측 설정"), minWidth: 110, cell: (w) => <span style={NOWRAP}>{w.languages.length ? <StatusIndicator type="info">{w.languages.join(", ")}</StatusIndicator> : <StatusIndicator type="stopped">{t("계측 안 함")}</StatusIndicator>}</span> },
              { id: "lang", header: t("언어"), minWidth: 150, cell: (w) => {
                const v = pending[key(w)] ?? w.languages[0];
                return <Select ariaLabel={t("{0}/{1} 언어", [w.namespace, w.name])} selectedOption={LANGS.find((l) => l.value === v) || null}
                  placeholder={t("언어 선택")} options={LANGS} expandToViewport
                  onChange={({ detail }) => setPending((old) => ({ ...old, [key(w)]: detail.selectedOption.value }))} />;
              } },
              { id: "act", header: "", minWidth: 110, cell: (w) => {
                const original = w.languages[0] || "";
                const v = pending[key(w)] ?? original;
                return <span style={NOWRAP}><Button wrapText={false} disabled={(!v && !original) || !installed || submitting} onClick={() => setAsk({ w, lang: v })}>
                  {!v && original ? t("계측 해제") : v === original && v ? t("다시 확인") : t("등록")}</Button></span>;
              } },
            ]}
          />
        )}
        {cluster && <Table header={<Header variant="h2" description={t("등록 작업은 롤아웃과 SDK 주입을 확인한 뒤 완료됩니다.")}>{t("최근 앱 등록 결과")}</Header>}
          items={jobs} empty={t("이 콘솔에서 실행한 앱 등록 작업이 없습니다.")}
          columnDefinitions={[
            { id: "title", header: t("작업"), cell: (j) => <Button variant="link" onClick={() => go(`/jobs/${j.id}`)}>{j.title}</Button> },
            { id: "status", header: t("상태"), cell: (j) => <StateBadge state={j.status} /> },
            { id: "result", header: t("확인 결과"), cell: (j) => j.result?.summary || j.step || "-" },
          ]} />}
        {cluster && (
          <Table header={<Header variant="h2" description={t("최근 3시간 Application Signals에 보고된 서비스")}
            actions={<Button iconName="refresh" onClick={() => load(cluster)}>{t("서비스 새로고침")}</Button>}>{t("등록된 서비스")}</Header>}
            loading={servicesLoading} items={services} empty={errors.services ? t("서비스를 조회할 수 없습니다.") : t("아직 보고된 서비스가 없습니다. 등록한 앱에 요청을 보낸 뒤 새로고침하세요.")}
            columnDefinitions={[{ id: "n", header: t("서비스"), cell: (s) => s.name }, { id: "e", header: "Environment", cell: (s) => s.environment }]} />
        )}
        {cluster && inUnifiedConsole() && services?.length > 0 && (
          <Alert type="info" header={t("보고된 서비스를 AI 조사 대상으로 쓰려면")}
            action={<Button onClick={() => { location.hash = "/ai-deploy"; }}>{t("AI 스택 배포 열기")}</Button>}>
            {t("AI 스택 배포 마법사의 \"서비스 조사\"를 켜고 조사할 서비스를 고릅니다. 이 화면의 등록은 지표·트레이스 수집까지만 합니다.")}
          </Alert>
        )}
      </SpaceBetween>
      <Modal visible={!!ask} onDismiss={() => setAsk(null)} header={t("워크로드 계측 변경")}
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={() => setAsk(null)}>{t("취소")}</Button>
          <Button variant="primary" loading={submitting} onClick={() => { const a = ask; setAsk(null); apply(a.w, a.lang); }}>{t("적용")}</Button>
        </SpaceBetween></Box>}>
        {ask && <Box>{tx("{0}의 {1}/{2}에 {3} 설정을 적용합니다. 설정이 바뀌면 Pod가 교체됩니다. Pod 준비와 SDK {4} 확인하며 결과는 작업 기록에 남습니다.", [cluster, ask.w.namespace, ask.w.name, ask.lang ? t("{0} 계측", [ask.lang]) : t("계측 해제"), ask.lang ? t("주입을") : t("해제를")])}</Box>}
      </Modal>
    </ContentLayout>
  );
}
