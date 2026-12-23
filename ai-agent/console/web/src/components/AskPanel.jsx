// 후속 질문: 조사 결과를 맥락으로 Harness 에 자연어 질문 → 답을 스트림으로 표시 (읽기 전용 도구만, 질문마다 Bedrock 비용)
import { useState } from "react";
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import PromptInput from "@cloudscape-design/components/prompt-input";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Avatar from "@cloudscape-design/chat-components/avatar";
import ChatBubble from "@cloudscape-design/chat-components/chat-bubble";
import SupportPromptGroup from "@cloudscape-design/chat-components/support-prompt-group";
import { stream } from "../api.js";
import { stripToolPrefix } from "../investigation-model.js";
import { appWording } from "../appsignals-model.js";
import Markdown from "../markdown.jsx";
import { t, getLang } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const SUGGESTIONS = [
  { id: "now", text: t("지금도 같은 문제가 계속되고 있어?") },
  { id: "why", text: t("근본 원인이라고 판단한 근거를 쉽게 설명해줘") },
  { id: "risk", text: t("제안한 조치를 실행하면 어떤 영향이 있어?") },
  { id: "prevent", text: t("재발을 막으려면 무엇을 바꿔야 해?") },
];

function ToolChips({ tools }) {
  if (!tools?.length) return null;
  return (
    <SpaceBetween direction="horizontal" size="xxs">
      {tools.map((t, i) => <span key={i} className="tool-chip" title={t.input || ""}>{stripToolPrefix(t.name)}</span>)}
    </SpaceBetween>
  );
}

export function ChatExchange({ chat, streaming }) {
  return (
    <SpaceBetween size="s">
      <ChatBubble type="outgoing" ariaLabel={t("질문")} avatar={<Avatar ariaLabel={t("사용자")} tooltipText={chat.asked_by} initials="ME" />}>
        {chat.question}
      </ChatBubble>
      <ChatBubble type="incoming" ariaLabel={t("에이전트 답변")} showLoadingBar={streaming && !chat.answer}
        avatar={<Avatar color="gen-ai" iconName="gen-ai" ariaLabel="AI DBOps Agent" tooltipText="AI DBOps Agent" loading={streaming} />}>
        <SpaceBetween size="xs">
          <ToolChips tools={chat.tools} />
          {chat.answer ? <Markdown text={chat.answer} /> : streaming ? <Box color="text-body-secondary">{t("분석 중…")}</Box> : null}
          {chat.error && <StatusIndicator type="error">{chat.error}</StatusIndicator>}
          {!streaming && chat.duration_s !== undefined && (
            <Box fontSize="body-s" color="text-body-secondary">
              {tx("{0}s · 도구 {1}회{2}", [chat.duration_s, chat.tools?.length || 0, chat.usage?.totalTokens ? t(" · 토큰 {0}", [chat.usage.totalTokens.toLocaleString()]) : ""])}
            </Box>
          )}
        </SpaceBetween>
      </ChatBubble>
    </SpaceBetween>
  );
}

// target: 인시던트의 대상. 애플리케이션 대상일 때만 설명·예시 문구가 서비스 조사에 맞게 바뀐다 (없거나 DB 대상이면 기존 문구)
export default function AskPanel({ incidentId, notify, onDone, target }) {
  const [text, setText] = useState("");
  const [current, setCurrent] = useState(null);

  const ask = async (q) => {
    const question = (q ?? text).trim();
    if (!question || current) return;
    setText("");
    let chat = { question, answer: "", tools: [] };
    setCurrent(chat);
    try {
      await stream(`/api/incidents/${incidentId}/ask`, (ev, d) => {
        if (ev === "tool") chat = { ...chat, tools: [...chat.tools, { name: d.name, input: "" }] };
        else if (ev === "tool_input") chat = { ...chat, tools: chat.tools.map((t, i) => (i === chat.tools.length - 1 ? { ...t, input: d.input } : t)) };
        else if (ev === "delta") chat = { ...chat, answer: chat.answer + d.text };
        else if (ev === "error") chat = { ...chat, error: d.error };
        else if (ev === "done") chat = { ...chat, done: true };
        setCurrent(chat);
      }, { body: { question, language: getLang() } });
      if (chat.error) notify("error", chat.error);
    } catch (e) {
      notify("error", e.message);
    } finally {
      setCurrent(null);
      onDone?.();
    }
  };

  return (
    <Container header={<Header variant="h3" description={appWording(target, "ask:description", t("조사 결과를 바탕으로 답합니다. 필요하면 읽기 전용 도구로 추가 조회합니다 (질문마다 Bedrock 비용 발생, DB 변경 없음)."))}>{t("에이전트에게 질문")}</Header>}>
      <SpaceBetween size="s">
        {current && <ChatExchange chat={current} streaming />}
        {!current && (
          <SupportPromptGroup ariaLabel={t("질문 예시")} alignment="horizontal" items={SUGGESTIONS}
            onItemClick={({ detail }) => ask(SUGGESTIONS.find((s) => s.id === detail.id).text)} />
        )}
        <PromptInput
          value={text}
          onChange={({ detail }) => setText(detail.value)}
          onAction={() => ask()}
          disabled={!!current}
          actionButtonIconName="send"
          actionButtonAriaLabel={t("질문 보내기")}
          placeholder={appWording(target, "ask:placeholder", t("예: 지금 이 세션을 종료하면 배치 작업은 어떻게 돼?"))}
          ariaLabel={t("후속 질문")}
          minRows={1}
          maxRows={6}
        />
      </SpaceBetween>
    </Container>
  );
}
