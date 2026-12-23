// 테마: 다크(기본) / 라이트. 사용자가 고른 값을 localStorage 에 둔다
import { applyMode, Mode } from "@cloudscape-design/global-styles";

const THEME_KEY = "dbops-console-theme";

export function currentTheme() {
  return localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark";
}

export function setTheme(mode) {
  localStorage.setItem(THEME_KEY, mode);
  applyMode(mode === "light" ? Mode.Light : Mode.Dark);
}
