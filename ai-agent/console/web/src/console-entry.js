// Token stays in the URL fragment until bootstrap, then only in sessionStorage.
export function consoleEntry(hash) {
  if (!String(hash).startsWith("#token=")) return null;
  const params = new URLSearchParams(hash.slice(1));
  const token = params.get("token");
  if (!token || !/^[A-Za-z0-9_-]+$/.test(token)) return null;
  const page = params.get("page");
  return { token, route: page === "home" ? "#/home" : "#/investigations" };
}
