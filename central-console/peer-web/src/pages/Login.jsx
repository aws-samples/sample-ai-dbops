import { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Form from "@cloudscape-design/components/form";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { api, setSession } from "../api.js";
import { t } from "../i18n.js";
export default function Login({ onLogin }) {
  const [name, setName] = useState(""); const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false); const [error, setError] = useState("");
  async function submit(event) {
    event.preventDefault(); setBusy(true); setError("");
    try { const session = await api("/api/login", { method: "POST", body: JSON.stringify({ username: name, password }) }); setPassword(""); setSession(session); onLogin(session); }
    catch (e) { setPassword(""); setError(e.message); } finally { setBusy(false); }
  }
  return <div className="settings-login"><Container header={<Header variant="h1" description={t("기존 중앙 콘솔 계정으로 로그인합니다. 기본 계정이나 기본 비밀번호는 제공하지 않습니다.")}>{t("AI DBOps 중앙 관리")}</Header>}>
    <form onSubmit={submit}><Form actions={<Button variant="primary" formAction="submit" loading={busy} disabled={!name || !password}>{t("로그인")}</Button>}><SpaceBetween size="l">
      {error && <Alert type="error">{error}</Alert>}
      <FormField label={t("사용자 이름")}><Input value={name} autoComplete="username" onChange={({ detail }) => setName(detail.value)} /></FormField>
      <FormField label={t("비밀번호")}><Input type="password" value={password} autoComplete="current-password" onChange={({ detail }) => setPassword(detail.value)} /></FormField>
      <Alert type="info">{t("설정 저장은 기존 승인 절차를 따릅니다. 운영 반영과 DB 조치 실행에는 별도 권한과 연결이 필요합니다.")}</Alert>
    </SpaceBetween></Form></form></Container></div>;
}
