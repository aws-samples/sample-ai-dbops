// 도구 호출 하나의 결과를 사람이 빠르게 읽는 요약으로 보여 준다 (서버 tool_view.summarize 결과).
// 시계열 → 평균·최대·최소·추이, 행 목록 → 표, 객체 → 키-값, EXPLAIN → 노드 트리. 원본 JSON 은 접어서 둔다.
// 상태(정상/임계 초과)는 Health Check 임계가 있는 지표에만 붙는다. 표시 시각은 KST로 고정한다.
// Application Signals 도구(appsignals___)의 텍스트 결과는 접지 않고 보여 주고, 결과 안의 트레이스 ID 는 워터폴 화면으로 잇는다.
import { useEffect, useState } from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import LineChart from "@cloudscape-design/components/line-chart";
import Link from "@cloudscape-design/components/link";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api } from "../api.js";
import { APPSIGNALS_ERROR_MARKER, isAppSignalsTool, readableObservation, primaryResultSection } from "../investigation-model.js";
import { splitTraceIds, textResult, traceHref } from "../appsignals-model.js";
import { fmtClock, fmtShortTime, fmtTime, fmtTimestampValue } from "../format.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

// 글 안의 X-Ray 트레이스 ID 를 워터폴 화면 링크로 바꾼다. ID 가 없으면 받은 문자열을 그대로 돌려준다 (DB 도구 결과는 그대로).
export function linkTraceIds(text) {
  if (typeof text !== "string") return text;
  const parts = splitTraceIds(text);
  if (parts.length === 1 && typeof parts[0] === "string") return text;
  return parts.map((p, i) => (typeof p === "string" ? p
    : <Link key={i} href={traceHref(p.traceId)} fontSize="inherit">{p.traceId}</Link>));
}

export function tzLabel() {
  return "KST";
}

export function fmtNum(v, unit) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  if (typeof v === "boolean" || isNaN(n)) return String(v);
  const s = Math.abs(n) >= 1000 ? n.toLocaleString("ko-KR", { maximumFractionDigits: 0 })
    : n.toLocaleString("ko-KR", { maximumFractionDigits: Math.abs(n) >= 10 ? 1 : 2 });
  return unit === "%" ? `${s}%` : s;
}

// 단위가 있는 값: B·B/s 는 KB/MB 로, s 는 ms/s/분으로, ms 는 ms/s 로 바꿔 읽기 쉽게
export function fmtUnit(v, unit) {
  if (v == null || isNaN(Number(v))) return "-";
  const n = Number(v);
  if (unit === "B" || unit === "B/s") {
    const tail = unit === "B/s" ? "/s" : "";
    const k = Math.abs(n);
    if (k >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)}GB${tail}`;
    if (k >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)}MB${tail}`;
    if (k >= 1024) return `${(n / 1024).toFixed(k >= 10240 ? 0 : 1)}KB${tail}`;
    return `${n.toFixed(0)}B${tail}`;
  }
  if (unit === "s") return n >= 120 ? t("{0}분", [(n / 60).toFixed(1)]) : n >= 1 ? `${n.toFixed(1)}s` : `${(n * 1000).toFixed(0)}ms`;
  if (unit === "ms") return n >= 1000 ? `${(n / 1000).toFixed(1)}s` : `${n.toFixed(0)}ms`;
  if (unit === "/s") return `${fmtNum(n)}/s`;
  return fmtNum(n, unit);
}

const interval = (s) => (!s ? "" : s < 60 ? t("{0}초 간격", [s]) : s % 60 === 0 ? t("{0}분 간격", [s / 60]) : t("{0}분 간격", [Math.round(s / 60)]));

function StatusMark({ st }) {
  if (!st) return null;
  return st.state === "abnormal"
    ? <StatusIndicator type="warning">{tx("임계 초과 ({0})", [st.rule])}</StatusIndicator>
    : <StatusIndicator type="info">{tx("절대 임계 이내 ({0}) · 기준선 이상 여부는 별도", [st.rule])}</StatusIndicator>;
}

// 시계열: 요약 한 줄 + 시간축(현지 시간)·값 축이 있는 선 그래프. 평소 수준(중앙값)과 Health Check 임계를 점선으로
function Series({ s }) {
  const u = (v) => fmtUnit(v, s.unit);
  const spike = s.peak_ratio && s.peak_ratio >= 2 && s.median > 0;
  const series = [{ title: s.name, type: "line", valueFormatter: u, data: s.points.map(([x, y]) => ({ x: new Date(x), y })) }];
  if (s.median != null && s.n >= 5) series.push({ title: t("조회 구간 중앙값 {0}", [u(s.median)]), type: "threshold", y: s.median, valueFormatter: u });
  if (s.status?.threshold != null) series.push({ title: t("임계 {0}", [u(s.status.threshold)]), type: "threshold", y: s.status.threshold, valueFormatter: u });
  return (
    <div className="tr-sec">
      <div className="tr-row">
        <b>{s.name}</b> <StatusMark st={s.status} />
        {s.labels && <Box variant="span" fontSize="body-s" color="text-body-secondary"> · {s.labels}</Box>}
      </div>
      <div className="tr-row">
        {tx("최대 {0} ({1})", [<b>{u(s.max)}</b>, fmtShortTime(s.max_at)])}{spike && <> {tx("· 구간 중앙값 {0}의 {1}", [u(s.median), <b>{tx("{0}배", [s.peak_ratio.toFixed(1)])}</b>])}</>} {tx("· 평균 {0} · 최소 {1} · 마지막 {2}", [u(s.avg), u(s.min), u(s.last)])}
      </div>
      <LineChart
        series={series}
        xScaleType="time"
        height={150}
        hideFilter
        hideLegend={series.length <= 1}
        xTickFormatter={fmtClock}
        yTickFormatter={u}
        xTitle={`${tzLabel()} · ${interval(s.interval_s)}`}
        ariaLabel={s.name}
        i18nStrings={{ xTickFormatter: fmtShortTime, detailPopoverDismissAriaLabel: t("닫기"), legendAriaLabel: t("범례"), chartAriaRoleDescription: t("선 그래프") }}
        empty={<Box textAlign="center" color="inherit">{t("데이터 없음")}</Box>}
      />
      {spike && <p className="muted">{t("중앙값은 이 조회 구간의 통계이며 장애 이전 정상 기준선을 뜻하지 않습니다.")}</p>}
    </div>
  );
}

function Table({ s, compact = false }) {
  const rows = compact ? s.rows.slice(0, 3) : s.rows;
  return (
    <div className="tr-sec">
      <Box fontSize="body-s" color="text-body-secondary">{tx("{0} · {1}행{2}", [s.name || t("조회 결과"), s.total, s.total > rows.length ? t(" 중 앞 {0}행", [rows.length]) : ""])}</Box>
      <div className="md-table-wrap">
        <table className="md-table tr-table">
          <thead><tr>{s.columns.map((c) => <th key={c}>{readableObservation(c)}</th>)}</tr></thead>
          <tbody>{rows.map((r, i) => <tr key={i}>{r.map((v, j) => <td key={j}>{typeof v === "number" ? fmtNum(v) : v == null ? "-" : linkTraceIds(String(fmtTimestampValue(v)))}</td>)}</tr>)}</tbody>
        </table>
      </div>
    </div>
  );
}

function KV({ s, compact = false }) {
  const items = compact ? s.items.slice(0, 6) : s.items;
  return (
    <div className="tr-sec">
      {s.name && <Box fontSize="body-s" color="text-body-secondary">{s.name}</Box>}
      <div className="tr-kv">
        {items.map(([k, v]) => (
          <div key={k}><span className="tr-k">{readableObservation(k)}</span> <b>{typeof v === "number" ? fmtNum(v) : linkTraceIds(String(fmtTimestampValue(v) ?? "-"))}</b>
            {s.status?.[k] && <> <StatusMark st={s.status[k]} /></>}</div>
        ))}
      </div>
      {s.total > items.length && <Box fontSize="body-s" color="text-body-secondary">{tx("외 {0}개", [s.total - items.length])}</Box>}
    </div>
  );
}

function Plan({ s }) {
  return (
    <div className="tr-sec tr-plan">
      {s.lines.map((l, i) => (
        <div key={i} style={{ paddingInlineStart: l.depth * 18 }}>
          {l.depth > 0 && "└ "}<b>{l.node}</b>{l.relation && <> on <code>{l.relation}</code></>}{l.index && <> using <code>{l.index}</code></>}
          <span className="tr-k"> {l.cost != null && `cost ${fmtNum(l.cost)}`}{l.rows != null && ` · rows ${fmtNum(l.rows)}`}{l.workers != null && ` · workers ${l.workers}`}</span>
          {l.filter && <div className="tr-k" style={{ paddingInlineStart: 18 }}>Filter: {l.filter}</div>}
        </div>
      ))}
    </div>
  );
}

function Section({ s, compact = false }) {
  if (s.kind === "series") return <Series s={s} />;
  if (s.kind === "table") return <Table s={s} compact={compact} />;
  if (s.kind === "kv") return <KV s={s} compact={compact} />;
  if (s.kind === "plan") return <Plan s={s} />;
  if (s.kind === "error") return <StatusIndicator type="error">{tx("도구 오류: {0}", [s.message])}</StatusIndicator>;
  return null;
}

// appsignals 도구의 텍스트 결과: 줄바꿈을 유지해 펼쳐서 보여 준다. 길면 앞 4,000자 + "더 보기"
function TextResult({ raw }) {
  const [expanded, setExpanded] = useState(false);
  const view = textResult(raw, expanded);
  return (
    <div className="tr-sec">
      <pre className="tr-text">{linkTraceIds(view.text)}</pre>
      {view.more && (
        <Button variant="inline-link" onClick={() => setExpanded(!expanded)}>
          {expanded ? t("접기") : t("더 보기 (나머지 {0}자)", [view.hidden.toLocaleString("ko-KR")])}
        </Button>
      )}
    </div>
  );
}

export default function ToolResult({ call, compact = false, observation = "" }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const useId = (call.sk || "").replace(/^PROGRESS#/, "");
  useEffect(() => {
    let alive = true;
    setData(null);
    setError(null);
    if (!call.pk || !/^[A-Za-z0-9_-]{1,64}$/.test(useId)) { setError(t("이전 형식 기록이라 결과를 불러올 수 없습니다")); return; }
    api(`/api/incidents/${call.pk}/tool/${useId}`).then((d) => alive && setData(d)).catch((e) => alive && setError(e.message));
    return () => { alive = false; };
  }, [call.pk, useId]);

  if (error) return <Box fontSize="body-s" color="text-status-warning">{error}</Box>;
  if (!data) return <Spinner />;
  const p = data.period || {};
  const sections = data.sections || [];
  const summarized = sections.some((s) => s.kind !== "text");
  const appsignals = isAppSignalsTool(call.tool) || isAppSignalsTool(data.tool);
  const failed = appsignals && String(data.raw || "").includes(APPSIGNALS_ERROR_MARKER);
  const primary = primaryResultSection(sections, observation);
  const main = compact ? primary ? [primary] : [] : sections;
  return (
    <div className="tr">
      {!compact && (data.title || data.subject || data.period) && (
        <div className="tr-head">
          {/* 시계열 이름과 같으면 제목은 그래프 쪽에만 */}
          {data.title && !sections.some((x) => x.kind === "series" && x.name === data.title) && <b>{data.title} · </b>}
          {data.subject && <code>{data.subject}</code>}
          {p.start && <Box fontSize="body-s" color="text-body-secondary">{tx("기간 {0} ~ {1}{2}", [fmtTime(p.start), fmtTime(p.end), p.minutes ? t(" ({0}분)", [p.minutes]) : ""])}</Box>}
          {!p.start && p.minutes && <Box fontSize="body-s" color="text-body-secondary">{tx("최근 {0}분", [p.minutes])}</Box>}
        </div>
      )}
      {main.map((s, i) => <Section key={i} s={s} compact={compact} />)}
      {compact && (sections.length > 1 || sections.some((s) => s.kind === "table" && s.rows.length > 3 || s.kind === "kv" && s.items.length > 6)) &&
        <details className="extra-results"><summary>{t("추가 조회 데이터")}</summary>
          {sections.map((s, i) => <Section key={i} s={s} />)}
        </details>}
      {/* appsignals: 텍스트 결과는 펼쳐서, 요약된 JSON 결과는 원문을 접어서 함께 둔다 (요약 표에는 트레이스의 segments 같은 중첩 구간이 빠진다).
          DB 도구는 이전과 같다: 텍스트 결과만 접힌 블록으로 */}
      {appsignals ? (
        <>
          {failed && <StatusIndicator type="warning">{t("도구 호출이 실패했습니다 · 이 결과는 근거로 쓰이지 않습니다")}</StatusIndicator>}
          {!summarized ? <TextResult raw={data.raw} />
            : !!data.raw && <details className="extra-results"><summary>{t("원문 보기")}</summary><TextResult raw={data.raw} /></details>}
        </>
      ) : !summarized && <details className="extra-results"><summary>{t("텍스트 응답")}</summary><pre className="md-pre">{data.raw}</pre></details>}
      {data.source === "preview" && (
        <Box fontSize="body-s" color="text-body-secondary">{tx("이 조사는 원본 저장 기능 이전이라 결과 앞 1,500자만 남아 있습니다{0}.", [summarized ? "" : t(" (요약 불가)")])}</Box>
      )}
      {data.stored_truncated && <Box fontSize="body-s" color="text-status-warning">{t("결과가 256KB 를 넘어 앞부분만 저장했습니다.")}</Box>}
      {!compact && data.query && <details className="source-details"><summary>{t("조회 조건")}</summary><div className="tool-input">{data.query}</div></details>}
    </div>
  );
}
