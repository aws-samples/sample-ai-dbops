import React, { useEffect, useState } from "react";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Container from "@cloudscape-design/components/container";
import SpaceBetween from "@cloudscape-design/components/space-between";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import Button from "@cloudscape-design/components/button";
import Alert from "@cloudscape-design/components/alert";
import { api, go } from "../api.js";
import { t } from "../i18n.js";

// DB에 읽기 전용 모니터링 계정을 만들고 암호를 Secrets Manager에 저장한다 (scripts/create-monitoring-user.sh)
export default function Accounts({ notify }) {
  const [inv, setInv] = useState(null);
  // identifier: 고른 DB 의 식별자. 서버가 자동 디스커버리용 비밀(/db-monitoring/<식별자>/credentials)의 이름을 정하는 데 쓴다
  const [f, setF] = useState({ engine: "", host: "", port: "", admin_user: "", admin_password: "", monitor_user: "monitor", secret_name: "", identifier: "" });
  useEffect(() => { api("/api/inventory/databases").then(setInv).catch((e) => notify("error", e.message)); }, []);
  // engine 은 수집기 종류의 내부 이름이다 (일반 RDS PostgreSQL 도 "aurora-postgresql"): 화면에는 마법사와 같은 이름을 쓴다
  const ENGINE_LABEL = { "aurora-mysql": "MySQL / Aurora MySQL", "aurora-postgresql": "PostgreSQL / Aurora PostgreSQL", sqlserver: "SQL Server" };
  const dbOpts = (inv?.databases || []).filter((d) => d.engine in ENGINE_LABEL)
    .map((d) => ({ value: d.endpoint, label: d.id, description: `${ENGINE_LABEL[d.engine]} · ${d.endpoint}`, db: d }));
  const up = (k, v) => setF((x) => ({ ...x, [k]: v }));
  const submit = () => api("/api/monitoring-user", { body: f })
    .then((j) => { setF((x) => ({ ...x, admin_password: "" })); go(`/jobs/${j.id}`); })
    .catch((e) => notify("error", e.message));
  return (
    <ContentLayout header={<Header variant="h1" description={t("DB마다 읽기 전용 계정을 만들고, 그 암호를 Secrets Manager에 안전하게 보관합니다")}>{t("모니터링 계정 만들기")}</Header>}>
      <SpaceBetween size="l">
        <Alert type="info">{t("이 호스트에서 DB 포트로 접속할 수 있어야 합니다(DB 보안 그룹이 이 호스트를 허용). DB가 다른 VPC에 있으면 이 호스트 보안 그룹의 아웃바운드에도 그 VPC 대역의 DB 포트를 열어야 합니다 — 통합 콘솔 호스트의 기본 아웃바운드는 자기 VPC와 443뿐입니다. 관리자 암호는 이번 실행에만 쓰고 저장·기록하지 않습니다. 모니터링 계정 암호는 콘솔이 무작위로 만들어 바로 Secrets Manager에 넣습니다.")}</Alert>
        <Container header={<Header variant="h2">{t("대상 DB")}</Header>}>
          <SpaceBetween size="m">
            <FormField label="DB" description={t("MySQL·PostgreSQL·SQL Server (Oracle·ElastiCache는 직접 만드세요)")}>
              <Select statusType={inv ? "finished" : "loading"} filteringType="auto" options={dbOpts} placeholder={t("DB 선택")}
                selectedOption={dbOpts.find((o) => o.value === f.host) || null}
                onChange={({ detail }) => {
                  const d = detail.selectedOption.db;
                  setF((x) => ({ ...x, engine: d.engine, host: d.endpoint, port: String(d.port || ""), admin_user: d.master_username || "", identifier: d.id,
                    secret_name: `db-monitoring/${d.id}/${x.monitor_user || "monitor"}` }));
                }} />
            </FormField>
            <ColumnLayout columns={2}>
              <FormField label={t("관리자 계정")}><Input value={f.admin_user} onChange={({ detail }) => up("admin_user", detail.value)} /></FormField>
              <FormField label={t("관리자 암호")} description={t("저장하지 않음")}>
                <Input type="password" value={f.admin_password} onChange={({ detail }) => up("admin_password", detail.value)} />
              </FormField>
              <FormField label={t("만들 모니터링 계정")}><Input value={f.monitor_user} onChange={({ detail }) => up("monitor_user", detail.value)} /></FormField>
              <FormField label={t("Secrets Manager 이름")} description={t("{0} 자동 디스커버리가 읽는 비밀(/db-monitoring/{1}/credentials)도 함께 저장합니다", [f.engine === "sqlserver"
                ? t("이미 있으면 계정과 비밀은 그대로 두고, 그 계정을 지금 있는 모든 사용자 데이터베이스에 다시 등록합니다(계정을 만든 뒤에 생긴 데이터베이스용).")
                : t("이미 있으면 덮어쓰지 않고 멈춥니다."), f.identifier || t("<DB 식별자>")])}>
                <Input value={f.secret_name} onChange={({ detail }) => up("secret_name", detail.value)} />
              </FormField>
            </ColumnLayout>
            <Button variant="primary" disabled={!f.host || !f.admin_user || !f.admin_password} onClick={submit}>{t("계정 만들기")}</Button>
          </SpaceBetween>
        </Container>
      </SpaceBetween>
    </ContentLayout>
  );
}
