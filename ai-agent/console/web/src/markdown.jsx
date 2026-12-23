// 최소 Markdown 렌더러 (제목, 목록, 표, 코드 블록, 굵게, 인라인 코드).
// 리포트·답변은 도구 결과(신뢰하지 않는 데이터)를 포함하므로 HTML 로 해석하지 않고 React 요소로만 만든다.
import Box from "@cloudscape-design/components/box";

function inline(text, keyBase) {
  const out = [];
  const re = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let last = 0;
  let m;
  let i = 0;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const tok = m[0];
    out.push(tok.startsWith("**")
      ? <b key={`${keyBase}-${i++}`}>{tok.slice(2, -2)}</b>
      : <code key={`${keyBase}-${i++}`} className="md-code">{tok.slice(1, -1)}</code>);
    last = m.index + tok.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

export default function Markdown({ text }) {
  const lines = (text || "").replace(/\r/g, "").split("\n");
  const blocks = [];
  let i = 0;
  let k = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("```")) {
      const body = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) body.push(lines[i++]);
      i++;
      blocks.push(<pre key={k++} className="md-pre">{body.join("\n")}</pre>);
      continue;
    }
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      const variant = ["h2", "h3", "h4", "h5"][h[1].length - 1];
      blocks.push(<Box key={k++} variant={variant} padding={{ top: "s" }}>{inline(h[2], k)}</Box>);
      i++;
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line)) {
      const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
        if (!/^\s*\|[\s:|-]+\|\s*$/.test(lines[i])) rows.push(lines[i].trim().slice(1, -1).split("|").map((c) => c.trim()));
        i++;
      }
      blocks.push(
        <div key={k++} className="md-table-wrap">
          <table className="md-table">
            <thead><tr>{(rows[0] || []).map((c, j) => <th key={j}>{inline(c, `${k}-h${j}`)}</th>)}</tr></thead>
            <tbody>{rows.slice(1).map((r, ri) => <tr key={ri}>{r.map((c, j) => <td key={j}>{inline(c, `${k}-${ri}-${j}`)}</td>)}</tr>)}</tbody>
          </table>
        </div>);
      continue;
    }
    if (/^\s*([-*]|\d+\.)\s+/.test(line)) {
      const ordered = /^\s*\d+\./.test(line);
      const items = [];
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) {
        const depth = Math.floor((lines[i].match(/^\s*/)[0].length) / 2);
        items.push({ depth, text: lines[i].replace(/^\s*([-*]|\d+\.)\s+/, "") });
        i++;
      }
      const List = ordered ? "ol" : "ul";
      blocks.push(<List key={k++} className="md-list">{items.map((it, j) =>
        <li key={j} style={{ marginInlineStart: `${it.depth * 16}px` }}>{inline(it.text, `${k}-${j}`)}</li>)}</List>);
      continue;
    }
    if (line.startsWith(">")) {
      blocks.push(<div key={k++} className="md-quote">{inline(line.replace(/^>\s?/, ""), k)}</div>);
      i++;
      continue;
    }
    if (line.trim() === "") { i++; continue; }
    const para = [line];
    i++;
    while (i < lines.length && lines[i].trim() !== "" && !/^(#{1,4}\s|```|\s*([-*]|\d+\.)\s|\s*\|)/.test(lines[i])) para.push(lines[i++]);
    blocks.push(<p key={k++} className="md-p">{inline(para.join(" "), k)}</p>);
  }
  return <div className="md">{blocks}</div>;
}
