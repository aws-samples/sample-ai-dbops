// 테마: 다크 / 라이트(기본). 사용자가 고른 값을 localStorage 에 둔다
import { applyMode, Mode } from "@cloudscape-design/global-styles";

const THEME_KEY = "dbops-console-theme";

export function currentTheme() {
  return localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light";
}

export function setTheme(mode) {
  localStorage.setItem(THEME_KEY, mode);
  applyMode(mode === "light" ? Mode.Light : Mode.Dark);
}
