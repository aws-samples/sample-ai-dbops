"""Plain-text daily report per recipient group and local date.

Input is the per-target outcome already computed by the service (values redacted at comparison
time). Every string is scrubbed again on the way out, the body is bounded, and anything left out
is counted, never silently dropped. Healthy no-change and first-baseline days are suppressed;
anything incomplete, failed, missed or unavailable is always reported, even with no changes.
"""
import hashlib
import json

from .engine import sanitize_text

MAX_MESSAGE_BYTES = 120_000
MAX_ITEMS_PER_TARGET = 60
SEND_STATUSES = ("changed", "attention")
KNOWN_STATUSES = ("changed", "attention", "no_change", "first_baseline")
STATUS_LABEL = {"changed": "변경 있음(changed)", "attention": "확인 필요(attention)",
                "no_change": "변경 없음(no_change)", "first_baseline": "첫 기준선 저장(first_baseline)"}
STATE_LABEL = {"compared": "비교", "first_baseline": "첫 기준선", "new_scope": "새 범위(기준선 시작)",
               "missing_scope": "오늘 수집에 없음(삭제 아님)", "baseline_gap": "기준선 공백",
               "baseline_unreadable": "기준선 읽기 실패", "incomplete_current": "오늘 수집 불완전",
               "incomplete_baseline": "기준선 불완전"}


def _status(entry):
    status = (entry.get("result") or {}).get("status")
    return status if status in KNOWN_STATUSES else "attention"


def group_fingerprint(group):
    material = {"id": group["id"], "name": group["name"], "topic_arn": group["topic_arn"],
                "emails": sorted(email.lower() for email in group["emails"]),
                "target_ids": sorted(group["target_ids"])}
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def _text(value, limit=300):
    if value is None:
        return "-"
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return sanitize_text(value, limit)


def _period(scope, current):
    base = scope.get("baseline_captured_at_local") or scope.get("baseline_captured_at") or scope.get("baseline_date")
    now = current.get("captured_at_local") or current.get("captured_at")
    text = f"{_text(base, 40)} -> {_text(now, 40)}"
    if scope.get("baseline_captured_at") and current.get("captured_at"):
        text += f" (UTC {_text(scope['baseline_captured_at'], 40)} -> {_text(current['captured_at'], 40)})"
    return text


def _target_lines(entry):
    result = entry.get("result") or {}
    status = _status(entry)
    current = result.get("current") or {}
    lines = [f"== {_text(entry['label'], 160)} [{entry['target']}] : {STATUS_LABEL.get(status, status)}"]
    if current.get("captured_at"):
        lines.append(f"   수집 시각(captured_at): {_text(current.get('captured_at_local') or current['captured_at'], 40)}"
                     + (f"  노드 식별자(identity): {_text(current.get('identity'), 160)}"
                        if current.get("identity") else ""))
    items, omitted = [], 0
    for flag in result.get("flags") or []:
        items.append(f"   ! {_text(flag.get('code'), 60)}: {_text(flag.get('detail'), 400)}")
    for scope in result.get("scopes") or []:
        state = scope.get("state")
        name = _text(scope.get("scope"), 200)
        if state == "compared":
            changes = scope.get("changes") or {}
            count = sum(len(changes.get(label) or []) for label in ("added", "removed", "changed"))
            items.append(f"   [{name}] 비교 기간 {_period(scope, current)}: "
                         + (f"변경 {count}건" if count or changes.get("omitted_count") else "변경 없음"))
            for label in ("added", "removed", "changed"):
                for item in changes.get(label) or []:
                    if label == "changed":
                        items.append(f"     ~ {_text(item.get('name'), 200)}: {_text(item.get('previous'))} -> "
                                     f"{_text(item.get('current'))}")
                    elif label == "added":
                        items.append(f"     + {_text(item.get('name'), 200)} = {_text(item.get('current'))}")
                    else:
                        items.append(f"     - {_text(item.get('name'), 200)} (삭제, 이전값 {_text(item.get('previous'))})")
            omitted += int(changes.get("omitted_count") or 0)
        else:
            items.append(f"   [{name}] {STATE_LABEL.get(state, '확인 필요')}({_text(state, 40)}): "
                         f"{_text(scope.get('detail'), 300)}")
    if len(items) > MAX_ITEMS_PER_TARGET:
        omitted += len(items) - MAX_ITEMS_PER_TARGET
        items = items[:MAX_ITEMS_PER_TARGET]
    lines.extend(items)
    if omitted:
        lines.append(f"   ... {omitted}개 항목은 메일 크기 제한으로 생략됨(omitted). 전체 기록은 저널에 참조된 "
                     "SSE-KMS 암호화 스냅샷 쌍입니다.")
    for limitation in (result.get("limitations") or [])[:10]:
        lines.append(f"   참고(limitation): {_text(limitation, 300)}")
    return lines


def compose(group, target_date, entries, timezone_name, now_text):
    """``entries``: [{target, label, result}] in the group's target order. Returns the decision and text."""
    statuses = [_status(entry) for entry in entries] or ["attention"]
    send = any(status in SEND_STATUSES for status in statuses)
    counts = {status: statuses.count(status) for status in sorted(set(statuses))}
    worst = "ATTENTION" if "attention" in statuses else ("CHANGED" if "changed" in statuses else "OK")
    subject = f"[AI DBOps][일일] {_text(group['name'], 60)} {target_date} {worst}"
    header = [f"AI DBOps 일일 설정·스키마 변경 리포트 - {_text(group['name'], 128)}",
              f"기준 일자(local date): {target_date} ({timezone_name}); 작성 시각 {now_text}",
              "대상별 상태 수(targets by status): "
              + ", ".join(f"{STATUS_LABEL.get(key, key)}={value}" for key, value in counts.items()),
              "비교 기간은 마지막 정상(완전) 기준선의 실제 수집 시각 -> 오늘 실제 수집 시각입니다.",
              ""]
    if not entries:
        header.append("! 이 수신 그룹에 대상(target)이 없습니다(no targets).")
    footer = ["", "비교 방식: 두 스냅샷 시점(기준선 수집 시각과 오늘 수집 시각) 사이의 최종 상태 차이만 표시합니다. "
              "그 사이에 생성 후 삭제되었거나 변경 후 원복된 항목, 중간 변경 횟수는 포함되지 않습니다.",
              "전달 방식: 표준 Amazon SNS 이메일(중복 전달 가능). 발송 완료(sent)는 SNS Publish 요청이 "
              "수락되었다는 뜻이며 받은편지함 도착을 보장하지 않습니다. 결과가 불확실한 발행(uncertain)은 "
              "자동 재시도하지 않습니다.",
              "비밀값·자격증명으로 보이는 값은 가려지며(<redacted>), 전체 스냅샷은 SSE-KMS 저장소에만 있습니다."]
    body, size = list(header), sum(len(line.encode()) + 1 for line in header + footer)
    dropped = 0
    ordered = sorted(entries, key=lambda entry: 0 if _status(entry) in SEND_STATUSES else 1)
    for entry in ordered:
        block = _target_lines(entry) + [""]
        block_size = sum(len(line.encode()) + 1 for line in block)
        if size + block_size > MAX_MESSAGE_BYTES - 200:
            dropped += 1
            continue
        body.extend(block)
        size += block_size
    if dropped:
        body.append(f"... 메일 크기 제한으로 대상 {dropped}개 섹션이 생략됨(targets omitted). "
                    "모든 대상의 결과는 실행 저널에 있습니다.")
    message = "\n".join(body + footer)
    return {"send": send, "subject": subject, "message": message, "counts": counts,
            "targets_omitted": dropped, "bytes": len(message.encode())}
