"""
Investigation 결과 검증과 리포트 (FR-INV-05, FR-RPT-01~03/06).

  parse   : Harness 최종 메시지에서 가설 트리 JSON 을 꺼내 계약을 검증. 위반이면 오류 목록 반환
            (상태 머신이 같은 세션에 1회 재요청)
  report  : 상태 결정 → 한국어 Markdown 리포트 → S3/Journal 기록 → 대상 잠금 해제
  fail    : Harness 실패·타임아웃 등 → Escalate 리포트 → 잠금 해제
"""

import calendar
import json
import re
import time

from botocore.exceptions import ClientError

from actions import catalog_for

from common import (journal_put, journal_update, load_cases, notify, now_iso, language_fields, s3_get_json, s3_put_json,
                    s3_put_text, step_log, table)

VERDICTS = {"root_cause_found", "healthy", "data_insufficient"}
H_STATUS = {"supported", "refuted", "inconclusive"}
H_ROLE = {"root_cause", "contributing", "symptom", "rejected", "open"}
STATUS_KO = {"Recommendation only": "완화 계획 제시 (조치 미실행)", "Healthy": "정상", "Data insufficient": "데이터 부족",
             "Escalate": "사람 확인 필요"}


# ───────────────────────────── 파싱 / 검증 ─────────────────────────────

def _harness_text(output: dict) -> str:
    content = ((output or {}).get("Output") or {}).get("Message", {}).get("Content", [])
    return "".join(c.get("Text", "") for c in content if isinstance(c, dict))


def _extract_json(text: str) -> dict | None:
    """코드 펜스나 앞뒤 문장이 붙어도 가장 바깥 JSON 객체를 꺼낸다."""
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    candidates = [m.group(1)] if m else []
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _walk(hyps: list) -> list[dict]:
    out = []
    for h in hyps or []:
        if isinstance(h, dict):
            out.append(h)
            out.extend(_walk(h.get("children")))
    return out


def validate(doc: dict, incident_id: str, case_ids: set[str]) -> list[str]:
    errors = []
    if doc.get("incident_id") != incident_id:
        errors.append(f"incident_id 는 '{incident_id}' 여야 합니다")
    if doc.get("verdict") not in VERDICTS:
        errors.append(f"verdict 는 {sorted(VERDICTS)} 중 하나여야 합니다")
    hyps = doc.get("hypotheses")
    if not isinstance(hyps, list):      # 모든 가설이 반증되면 판정 입력에 가설이 없어 빈 배열일 수 있다
        errors.append("hypotheses 는 배열이어야 합니다")
        hyps = []
    ids = set()
    for h in _walk(hyps):
        hid = h.get("id")
        if not isinstance(hid, str) or not hid:
            errors.append("모든 가설에 문자열 id 가 필요합니다")
        ids.add(hid)
        if h.get("status") not in H_STATUS:
            errors.append(f"{hid}: status 는 {sorted(H_STATUS)} 중 하나")
        if h.get("role") not in H_ROLE:
            errors.append(f"{hid}: role 은 {sorted(H_ROLE)} 중 하나")
        cid = h.get("case_id")
        if cid is not None and cid not in case_ids:
            errors.append(f"{hid}: case_id '{cid}' 는 카탈로그에 없습니다 (없으면 null)")
        if not isinstance(h.get("evidence_for", []), list) or not isinstance(h.get("evidence_against_checked", []), list):
            errors.append(f"{hid}: evidence_for / evidence_against_checked 는 배열")
    rc = doc.get("root_cause")
    if not isinstance(rc, dict):
        errors.append("root_cause 객체가 필요합니다")
        rc = {}
    rc_id = rc.get("hypothesis_id")
    if doc.get("verdict") == "root_cause_found":
        target = next((h for h in _walk(hyps) if h.get("id") == rc_id), None)
        if not target:
            errors.append("verdict=root_cause_found 이면 root_cause.hypothesis_id 가 가설 id 를 가리켜야 합니다")
        elif target.get("status") != "supported":
            errors.append(f"root cause 가설 {rc_id} 의 status 는 supported 여야 합니다")
    elif rc_id is not None:
        errors.append("verdict 가 healthy/data_insufficient 이면 root_cause.hypothesis_id 는 null")
    for key in ("investigation_gaps", "recommendations", "contributing"):
        if not isinstance(doc.get(key, []), list):
            errors.append(f"{key} 는 배열이어야 합니다")
    return errors


def parse(event: dict) -> dict:
    incident_id, engine = event["incident_id"], event["engine"]
    text = _harness_text(event.get("harness_output"))
    doc = _extract_json(text)
    case_ids = {c["case_id"] for c in load_cases(engine)}
    errors = ["마지막 메시지에서 JSON 객체를 찾지 못했습니다"] if doc is None else validate(doc, incident_id, case_ids)
    attempt = int(event.get("attempt", 1))
    if not errors:
        # 판정이 검증된 관찰·출처와 어긋나거나 보류 결과를 임의로 승격하지 않는지 확인
        import reasoning  # noqa: PLC0415  (순환 import 방지)
        violations = reasoning.enforce_final(doc, incident_id)
        if violations and attempt == 1:
            errors = violations
        elif violations:
            doc = reasoning.downgrade(doc, violations)
    s3_put_json(f"journal/{incident_id}/inv/attempt-{attempt}.json",
                {"text": text, "errors": errors, "usage": (event.get("harness_output") or {}).get("Usage")})
    if errors:
        repair = ("직전 출력이 출력 계약을 어겼습니다. 아래 오류를 고쳐 같은 조사 결과를 JSON 하나로만 다시 출력하세요. "
                  "도구를 다시 호출하지 마세요.\n- " + "\n- ".join(errors[:20]))
        return {"valid": False, "errors": errors[:20], "repair_message": repair}
    import reasoning  # noqa: PLC0415  (순환 import 방지)
    doc = reasoning.merge_rejected(doc, incident_id)
    doc["result_view"] = reasoning.result_view(doc)
    # 권고는 모두 승인 필요 (모델 출력과 무관하게 강제)
    for r in doc.get("recommendations", []):
        if isinstance(r, dict):
            r["requires_approval"] = True
    ref = s3_put_json(f"journal/{incident_id}/inv/result.json", doc)
    # 승인 화면(FR-APR-03)이 root cause·근거·기각 가설을 보여 줄 수 있도록 검증 직후 기록
    journal_put(incident_id, "INV", {"verdict": doc.get("verdict"), "root_cause": doc.get("root_cause"),
                                     "symptom_summary": str(doc.get("symptom_summary", ""))[:1000],
                                     "user_answer": str(doc.get("user_answer", ""))[:1000],
                                     "hypotheses": doc.get("hypotheses"), "result_view": doc.get("result_view"),
                                     "recommendations": doc.get("recommendations"),
                                     "investigation_gaps": doc.get("investigation_gaps"), "state": "complete"})
    out = {"valid": True, "result_ref": ref, "verdict": doc["verdict"]}
    if doc["verdict"] == "root_cause_found":
        # Planner 입력: 조사 결과 + 대상 + 이 엔진의 실행 가능 조치 카탈로그 (정책은 매번 코드에서 읽음, FR-PLAN-06)
        meta = table().get_item(Key={"pk": incident_id, "sk": "META"})["Item"]
        target = json.loads(json.dumps(meta["target"], default=str))
        investigation = {k: doc.get(k) for k in ("symptom_summary", "hypotheses", "root_cause", "contributing",
                                                 "recommendations", "investigation_gaps")}
        # An executable plan must address validated findings, not refuted/open alternatives.
        investigation["hypotheses"] = [h for h in _walk(doc.get("hypotheses"))
                                       if h.get("status") == "supported" and h.get("role") in ("root_cause", "contributing")]
        investigation["result_view"] = doc["result_view"]
        # 영향 범위(blast radius) 판단용: 토폴로지·접속 클라이언트·최근 변경 (컨텍스트 단계 결과)
        ctx = table().get_item(Key={"pk": incident_id, "sk": "CONTEXT"}).get("Item") or {}
        context = json.loads(json.dumps({k: ctx.get(k) for k in ("topology", "runtime_clients", "recent_changes")},
                                        default=str))
        out["planner_message"] = json.dumps({"incident_id": incident_id, **language_fields(meta.get("language")),
                                             "target": target,
                                             "investigation": investigation, "context": context,
                                             "action_catalog": catalog_for(engine)}, ensure_ascii=False,
                                            default=str)  # DynamoDB 에서 읽은 숫자는 Decimal (PG11 R2 조사 중단)
    return out


# ───────────────────────────── 리포트 ─────────────────────────────

def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.4g}"
    return str(v)


def _target_line(t: dict) -> str:
    if t.get("engine") == "application":
        return f"대상: 서비스 {t.get('service')} ({t.get('environment')}) | 엔진 application | {t['server_id']}"
    if t.get("cluster_id"):
        readers = ", ".join(t.get("reader_instances", [])) or "-"
        return (f"대상: {t['cluster_id']} (writer `{t['writer_instance']}`, reader {readers}) | "
                f"엔진 {t['engine']} {t.get('engine_version', '')} | {t['server_id']}")
    if t.get("replication_group_id"):
        return (f"대상: {t['replication_group_id']} (primary `{t.get('primary_node')}`) | "
                f"엔진 {t['engine']} | {t['server_id']}")
    return f"대상: {t.get('instance_id')} | 엔진 {t['engine']} {t.get('engine_version', '')} | {t['server_id']}"


OUTCOME_KO = {"holds": "가설 유지", "contradicts": "가설과 모순", "unclear": "판단 불가"}


def _hyp_lines(hyps: list, depth: int = 0) -> list[str]:
    icon = {"supported": "✅", "refuted": "❌", "inconclusive": "❔"}
    out = []
    for h in hyps or []:
        pad = "  " * depth
        out.append(f"{pad}- {icon.get(h.get('status'), '•')} **{h.get('id')}** [{h.get('case_id') or '케이스 없음'}] "
                   f"{h.get('statement', '')} — {h.get('status')} / {h.get('role')}")
        for e in h.get("evidence_for", []) or []:
            out.append(f"{pad}  - 지지: `{e.get('tool', '')}` {e.get('observation', '')}")
        for e in h.get("evidence_against_checked", []) or []:
            if e.get("observed") or e.get("if_wrong"):     # 새 형식: 질문 / 틀렸다면 / 실제 / 결과
                mark = OUTCOME_KO.get(e.get("outcome"), e.get("outcome") or "-")
                out.append(f"{pad}  - 반증 확인 [{mark}] {e.get('check', '')} (`{e.get('tool', '')}`)")
                out.append(f"{pad}    - 틀렸다면: {e.get('if_wrong', '-')} / 실제: {e.get('observed', '-')}")
                if e.get("outcome_note"):
                    out.append(f"{pad}    - {e['outcome_note']}")
            else:
                out.append(f"{pad}  - 반증 확인: {e.get('check', '')} → {e.get('result', '')}")
        if h.get("reason"):
            out.append(f"{pad}  - 판정 이유: {h['reason']}")
        out.extend(_hyp_lines(h.get("children"), depth + 1))
    return out


def _token_line(usage: dict) -> str:
    """E2E4-m2: 입력·출력만 쓰면 프롬프트 캐시 토큰(합계의 대부분)이 빠져 비용 판단이 왜곡된다.
    합계와 캐시 계열 키를 함께 쓰고, 캐시 키가 없으면 합계−입력−출력을 '캐시 등'으로, 캐시 키가 있어도
    남는 토큰은 '기타'로 드러낸다. 합계가 입력+출력보다 작거나 같으면 추가 항목을 만들지 않는다."""
    inp, out, total = (int(usage.get(k, 0) or 0) for k in ("InputTokens", "OutputTokens", "TotalTokens"))
    parts = [f"입력 {inp:,}", f"출력 {out:,}"]
    cache = {k: int(v) for k, v in usage.items() if "cache" in k.lower() and isinstance(v, int) and v}
    labels = {"read": "캐시 읽기", "write": "캐시 쓰기"}
    for k in sorted(cache):
        kind = next((ko for en, ko in labels.items() if en in k.lower()), k)
        parts.append(f"{kind} {cache[k]:,}")
    rest = total - inp - out - sum(cache.values())
    if rest > 0:
        # 캐시 키가 일부만 와도 남는 토큰을 숨기지 않는다(합계 = 입력 + 출력 + 나열한 항목).
        parts.append(f"캐시 등(합계−입력−출력) {rest:,}" if not cache else f"기타(합계−입력−출력−캐시) {rest:,}")
    if total:
        return f"- 토큰: 합계 {total:,} ({' / '.join(parts)})"
    return f"- 토큰: {' / '.join(parts)}"


def _markdown(meta: dict, hc: dict, doc: dict | None, status: str, usage: dict, duration_s: float,
              note: str = "") -> str:
    t = meta["target"]
    title = "애플리케이션 인시던트 리포트" if t.get("engine") == "application" else "DB 인시던트 리포트"
    lines = [_target_line(t), "", f"# {title} {meta['incident_id']}", "",
             f"- 상태: **{status}** ({STATUS_KO.get(status, status)})",
             f"- 시작: {meta.get('started_at')} / 종료: {now_iso()} / 소요 {duration_s:.0f}초",
             f"- 증상(입력): {meta.get('signal', {}).get('symptom') or '-'}",
             _token_line(usage), ""]
    if note:
        lines += [f"> {note}", ""]
    if doc:
        lines += ["## 요약", "", doc.get("symptom_summary", "-"), ""]
        rc = doc.get("root_cause") or {}
        if rc.get("hypothesis_id"):
            lines += [f"**Root cause:** {rc['hypothesis_id']} (확신도 {rc.get('confidence')}, 근거 {rc.get('basis')})", ""]
        lines += ["## 가설 트리", ""] + _hyp_lines(doc.get("hypotheses")) + [""]
        recs = doc.get("recommendations") or []
        if recs:
            lines += ["## 권고 (모두 사람 승인 필요, 실행하지 않음)", "", "| # | 액션 ID | 권고 | 위험도 | 내용 |", "|---|---|---|---|---|"]
            for i, r in enumerate(recs, 1):
                detail = str(r.get("detail", "")).replace("\n", " ").replace("|", "\\|")
                lines.append(f"| {i} | {r.get('action_id') or '-'} | {r.get('title', '')} | {r.get('risk', '')} | {detail} |")
            lines.append("")
        gaps = doc.get("investigation_gaps") or []
        if gaps:
            lines += ["## 수집 공백", ""] + [f"- {g.get('area')}: {g.get('reason')}" for g in gaps] + [""]
        extra = doc.get("additional_checks") or []
        if extra:
            lines += ["## 추가 확인 권고", ""] + [f"- {x}" for x in extra] + [""]
    lines += _mitigation_lines(meta["incident_id"])
    lines += ["## Health Check", "", f"ABNORMAL {hc.get('counts', {}).get('ABNORMAL', 0)} / "
              f"UNKNOWN {hc.get('counts', {}).get('UNKNOWN', 0)} / OK {hc.get('counts', {}).get('OK', 0)}", "",
              "| 상태 | 점검 | 현재값 | 직전 1시간 | 전주 | 비고 |", "|---|---|---|---|---|---|"]
    for r in hc.get("results", []):
        lines.append(f"| {r['status']} | {r['id']} {r['title']} | {_fmt(r.get('value'))} {r.get('unit', '')} | "
                     f"{_fmt(r.get('baseline_1h'))} | {_fmt(r.get('baseline_1w'))} | {r.get('note', '')} |")
    return "\n".join(lines) + "\n"


def _mitigation_lines(incident_id: str) -> list[str]:
    plan = table().get_item(Key={"pk": incident_id, "sk": "PLAN"}).get("Item")
    if not plan or plan.get("state") != "valid":
        return []
    out = ["## 조치 계획", "", plan.get("summary", ""), "", "| 단계 | 분류 | 조치 | 인자 | 위험도 | 사유 |", "|---|---|---|---|---|---|"]
    for key in ("executable_steps", "human_steps", "blocked_steps"):
        for st in plan.get(key, []):
            g = st.get("gate", {})
            params = json.dumps(st.get("params", {}), ensure_ascii=False, default=str).replace("|", "\\|")
            out.append(f"| {st.get('step_id')} {st.get('title', '')} | {g.get('class')} | {st.get('action')} | "
                       f"`{params}` | {st.get('risk', '')} | {g.get('reason', '')} |")
    out.append("")
    appr = table().get_item(Key={"pk": incident_id, "sk": "APPROVAL"}).get("Item")
    if appr:
        out += ["## 승인", "", f"- 상태: {appr.get('state')} / 승인자: {appr.get('approver', '-')} / "
                f"승인 {appr.get('approved', [])} / 거절 {appr.get('rejected', [])}", ""]
    ver = table().get_item(Key={"pk": incident_id, "sk": "VERIFY"}).get("Item")
    if ver:
        out += ["## 실행과 검증", "", f"- 판정: **{ver.get('verdict')}** ({ver.get('verdict_basis')})", ""]
        for r in ver.get("exec_results", []):
            res = r.get("result") or {}
            out.append(f"- {r.get('step_id')} {r.get('action')}: {r.get('status')} "
                       f"{res.get('sql_executed', '') or res.get('message', '') or r.get('reason', '') or res.get('error', '')}")
        checks = list(ver.get("action_checks") or [])
        post = ver.get("postcheck") or {}
        if checks or post.get("checks"):
            out += ["", "### 조치 후 확인", "", "| 단계 | 확인 항목 | 기대 | 실제 | 결과 | 확인 주체 |", "|---|---|---|---|---|---|"]
            for c in checks:
                out.append(f"| {c.get('step_id')} | {c.get('check')} | {c.get('expected')} | {c.get('actual')} | "
                           f"{c.get('outcome')} | 코드(실행 전후 값) |")
            for c in post.get("checks") or []:
                who = f"에이전트 `{c.get('tool')}`" + (" (미검증)" if c.get("unverified") else "")
                out.append(f"| {c.get('step_id')} | {str(c.get('criterion', '')).replace('|', '/')} | 계획의 성공 기준 | "
                           f"{str(c.get('observed', '')).replace('|', '/')} | {str(c.get('outcome', '')).upper()} | {who} |")
            if post.get("summary"):
                out += ["", f"- 에이전트 요약: {post['summary']}"]
        if ver.get("comparisons"):
            out += ["", "| 점검 | 실행 전 | 실행 후 | 결과 |", "|---|---|---|---|"]
            for c in ver["comparisons"]:
                out.append(f"| {c['id']} {c.get('title', '')} | {_fmt(c.get('before'))} ({c.get('before_status')}) | "
                           f"{_fmt(c.get('after'))} ({c.get('after_status')}) | {c['outcome']} |")
        out.append("")
    return out


_SEVERITY = {"root_cause": "high", "contributing": "medium"}


def findings(incident_id: str, target: dict, doc: dict | None) -> list[dict]:
    """T1 호환 findings[] (FR-RPT-05). 가설 트리에서 결정론적으로 만든다.

    issue_key = <대상>:<case_id> → 같은 원인이 반복되면 같은 issue_key.
    supported 이면서 root_cause/contributing 인 가설만 포함한다.
    """
    if not doc:
        return []
    recs = doc.get("recommendations") or []
    out = []
    for h in _walk(doc.get("hypotheses")):
        if h.get("status") != "supported" or h.get("role") not in _SEVERITY:
            continue
        key = f"{target.get('target_id')}:{h.get('case_id') or 'UNMAPPED-' + str(h.get('id'))}"
        case_prefix = (h.get("case_id") or "#") + "-"
        rec = next((r for r in recs if str(r.get("action_id") or "").startswith(case_prefix)), recs[0] if recs else {})
        out.append({"issue_key": key, "severity": _SEVERITY[h["role"]], "case_id": h.get("case_id"),
                    "summary": h.get("statement", "")[:300], "recommendation": (rec or {}).get("title", ""),
                    "incident_id": incident_id})
    return out


def _release_lock(target_id: str, incident_id: str) -> None:
    try:
        table().delete_item(Key={"pk": f"TARGET#{target_id}", "sk": "OPEN"},
                            ConditionExpression="incident_id = :i", ExpressionAttributeValues={":i": incident_id})
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def _sum_usage(outputs: list) -> dict:
    base = ("InputTokens", "OutputTokens", "TotalTokens")
    total = {k: 0 for k in base}
    for o in outputs or []:
        u = (o or {}).get("Usage") or {}
        for k in base:
            total[k] += int(u.get(k, 0) or 0)
        # 캐시 계열 키(예: CacheReadInputTokens)가 오면 이름 그대로 더해 둔다(리포트 토큰 줄·저널 usage).
        #   숫자만 더한다. 같은 키가 뒤 응답에 다시 와도 같은 검사를 거친다(bool·문자열은 무시).
        for k, v in u.items():
            if k not in base and "cache" in k.lower() and isinstance(v, (int, float)) and not isinstance(v, bool):
                total[k] = total.get(k, 0) + int(v)
    return total


def _finish(event: dict, status: str, doc: dict | None, note: str = "", inv_state: str = "complete") -> dict:
    started = time.time()
    incident_id = event["incident_id"]
    meta = table().get_item(Key={"pk": incident_id, "sk": "META"})["Item"]
    hc = table().get_item(Key={"pk": incident_id, "sk": "HC"}).get("Item") or {}
    usage = _sum_usage(event.get("harness_outputs"))
    start_ts = calendar.timegm(time.strptime(meta["started_at"], "%Y-%m-%dT%H:%M:%SZ"))
    duration = time.time() - start_ts
    md = _markdown(meta, hc, doc, status, usage, duration, note)
    report_ref = s3_put_text(f"journal/{incident_id}/report.md", md)
    if doc:
        journal_put(incident_id, "INV", {"verdict": doc.get("verdict"), "root_cause": doc.get("root_cause"),
                                     "symptom_summary": str(doc.get("symptom_summary", ""))[:1000],
                                     "user_answer": str(doc.get("user_answer", ""))[:1000],
                                         "hypotheses": doc.get("hypotheses"), "result_view": doc.get("result_view"),
                                         "recommendations": doc.get("recommendations"),
                                         "investigation_gaps": doc.get("investigation_gaps"), "state": inv_state})
    root = (doc or {}).get("root_cause") or {}
    found = findings(incident_id, meta["target"], doc)
    if found:
        s3_put_json(f"journal/{incident_id}/findings.json", found)
    journal_put(incident_id, "REPORT", {"status": status, "report_ref": report_ref, "usage": usage,
                                        "duration_s": round(duration, 1), "note": note, "findings": found})
    journal_update(incident_id, "META", status=status, finished_at=now_iso(), report_ref=report_ref,
                   root_cause_hypothesis=root.get("hypothesis_id"), usage=usage)
    _release_lock(meta["target"]["target_id"], incident_id)
    notify(f"[DBOps] {status} · {meta['target']['target_id']}",
           f"{incident_id}\n상태: {status}\nroot cause: {root.get('hypothesis_id') or '-'}\n{note}\n\n"
           f"리포트: {report_ref}\n콘솔: #/incident/{incident_id}\n\n" + md[:3000])
    step_log(incident_id, "report", started, status=status)
    return {"status": status, "report_ref": report_ref, "usage": usage}


def report(event: dict) -> dict:
    parsed = event.get("parsed") or {}
    if not parsed.get("valid"):
        return _finish(event, "Escalate", None, note="조사 결과가 출력 계약을 만족하지 못했습니다 (재요청 1회 후). "
                       f"오류: {'; '.join(parsed.get('errors', [])[:5])}", inv_state="incomplete")
    doc = s3_get_json(parsed["result_ref"])
    status = {"root_cause_found": "Recommendation only", "healthy": "Healthy",
              "data_insufficient": "Data insufficient"}[doc["verdict"]]
    note = ""
    if doc["verdict"] == "root_cause_found":
        status, note = _mitigation_status(event["incident_id"])
    return _finish(event, status, doc, note=note)


def _mitigation_status(incident_id: str) -> tuple[str, str]:
    """계획·승인·실행·검증 결과로 최종 상태 결정 (FR-RPT-03, FR-VER-03)."""
    plan = table().get_item(Key={"pk": incident_id, "sk": "PLAN"}).get("Item")
    if not plan or plan.get("state") != "valid":
        return "Recommendation only", "실행할 조치 계획을 만들지 못해 완화 방안만 제시합니다." if plan else ""
    if not plan.get("executable_steps"):
        return "Recommendation only", "실행 수단이 있는 조치가 없어 사람 절차만 제시합니다."
    appr = table().get_item(Key={"pk": incident_id, "sk": "APPROVAL"}).get("Item") or {}
    if appr.get("state") == "EXPIRED":
        return "Not approved", "승인 유효 시간이 지나 실행하지 않았습니다."
    if not appr.get("approved"):
        return "Not approved", "승인된 단계가 없어 실행하지 않았습니다."
    ver = table().get_item(Key={"pk": incident_id, "sk": "VERIFY"}).get("Item") or {}
    verdict = ver.get("verdict")
    if verdict == "RESOLVED":
        return "Resolved", ver.get("verdict_basis", "")
    return "Escalate", f"검증 결과 {verdict or '없음'}: {ver.get('verdict_basis', '실행 또는 검증 단계가 끝나지 않았습니다')}"


def fail(event: dict) -> dict:
    """Harness 오류·타임아웃 등. 원인 메시지를 남기고 Escalate."""
    err = event.get("error") or {}
    note = f"조사 단계 실패: {err.get('Error', '')} {str(err.get('Cause', ''))[:500]}".strip()
    return _finish(event, "Escalate", None, note=note, inv_state="failed")
