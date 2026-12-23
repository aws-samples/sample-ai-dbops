// JSX 안의 문장. tx("대상 {0} 를 확인했습니다", [<b>{name}</b>]) — 영어는 어순이 달라서 문장을 통째로 옮긴다 (i18n.js 참고).
// 값이 모두 글·숫자면 문자열을, 화면 조각이 섞여 있으면 조각을 순서대로 담은 Fragment 를 돌려준다.
import { createElement, Fragment } from "react";
import { sentence } from "./i18n.js";

export function tx(text, values = []) {
  const parts = sentence(text, values);
  return parts.every((part) => typeof part === "string") ? parts.join("") : createElement(Fragment, null, ...parts);
}
