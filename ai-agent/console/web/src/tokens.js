// Cloudscape 디자인 토큰을 우리 CSS 변수(--dbops-*)로 연결한다. 토큰 값은 var(--hash) 참조라 다크/라이트 전환을 그대로 따른다.
// applyMode 가 다크 모드 클래스를 <body> 에 붙이므로 <html> 이 아니라 <body> 에 정의해야 다크 값으로 풀린다
import * as t from "@cloudscape-design/design-tokens";

const MAP = {
  "--dbops-border": t.colorBorderDividerDefault,
  "--dbops-text": t.colorTextBodyDefault,
  "--dbops-text-2": t.colorTextBodySecondary,
  "--dbops-accent": t.colorTextStatusInfo,
  "--dbops-bg": t.colorBackgroundContainerContent,
  "--dbops-shade": t.colorBackgroundCellShaded,
};

export function applyTokens() {
  for (const [k, v] of Object.entries(MAP)) document.body.style.setProperty(k, v);
}
