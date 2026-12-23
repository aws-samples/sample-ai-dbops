"""
트러블슈팅 케이스집(pptx) → 엔진별 케이스 카탈로그(JSON) 생성.

입력: DBOPS_메트릭_로그_기반_트러블슈팅_Custom표시_<날짜>.pptx (레포 밖 자료, 경로를 인자로 받음)
출력: ai-agent/harness-project/catalog/cases_<engine>.json

케이스 슬라이드는 2장 1세트입니다.
  [1/2] 원인·지표 : 트러블 상황 / DB 내부 원인 경로 / 왜 지표가 변하는가
  [2/2] 감별·대응 : 로그 근거 / 원인을 구별할 확인 / 단정하지 말 것 / A01.. 후보 조치
Investigator 입력에는 엔진별 요약(id, 제목, 상황, 감별 확인)만 넣고, 전체는 Journal/리포트에서 참조합니다.

실행: python3 build_catalog.py <pptx 경로>     (python-pptx 필요)
"""

import json
import re
import sys
from pathlib import Path

from pptx import Presentation

OUT_DIR = Path(__file__).resolve().parent
ENGINES = {"PG": "postgresql", "MY": "mysql", "SS": "sqlserver", "VK": "valkey", "DY": "dynamodb"}
CASE_RE = re.compile(r"^((PG|MY|SS|VK|DY)-TS-\d{3})\s{2,}(.+)$")
ACTION_RE = re.compile(r"^(A\d{2})\s*\|")
SECTIONS = ("트러블 상황", "DB 내부 원인 경로", "왜 지표가 변하는가", "로그 근거 (설정 조건부)",
            "원인을 구별할 확인", "단정하지 말 것")
KEYS = {"트러블 상황": "situation", "DB 내부 원인 경로": "cause_path", "왜 지표가 변하는가": "metric_reason",
        "로그 근거 (설정 조건부)": "log_evidence", "원인을 구별할 확인": "differential_checks",
        "단정하지 말 것": "do_not_conclude"}
# 슬라이드 공통 머리글/바닥글 (본문 아님)
NOISE = re.compile(r"^(AI DBOps\s*\||PostgreSQL|MySQL|SQL Server|Valkey|DynamoDB|ElastiCache|Oracle|\d+$|"
                   r"본문은 요약|근거 행:|직접/보조|표시 기준|수집: |.*신규 보완 추가)")


def _lines(slide) -> list[str]:
    out = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            for p in shape.text_frame.paragraphs:
                t = "".join(r.text for r in p.runs).strip()
                if t:
                    out.append(t)
    return out


def parse(pptx_path: str) -> dict[str, dict]:
    cases: dict[str, dict] = {}
    for slide in Presentation(pptx_path).slides:
        lines = _lines(slide)
        if not lines:
            continue
        m = CASE_RE.match(lines[0])
        # 케이스 상세 슬라이드만 (찾아보기 목록 슬라이드는 첫 줄이 케이스가 아님)
        if not m or not any(s in lines for s in SECTIONS):
            continue
        cid, prefix, title = m.group(1), m.group(2), m.group(3).strip()
        case = cases.setdefault(cid, {"case_id": cid, "engine": ENGINES[prefix], "title": title, "actions": []})
        section, action = None, None
        for line in lines[1:]:
            if line in SECTIONS:
                section, action = KEYS[line], None
                continue
            am = ACTION_RE.match(line)
            if am:
                action = {"action_id": f"{cid}-{am.group(1)}", "text": ""}
                case["actions"].append(action)
                section = None
                continue
            if NOISE.match(line):
                continue
            if action is not None and not action["text"]:
                action["text"] = line
            elif section:
                case[section] = (case.get(section, "") + " " + line).strip()
    return cases


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("사용법: python3 build_catalog.py <트러블슈팅 케이스집 pptx>")
    cases = parse(sys.argv[1])
    by_engine: dict[str, list] = {}
    for c in sorted(cases.values(), key=lambda x: x["case_id"]):
        by_engine.setdefault(c["engine"], []).append(c)
    for engine, items in by_engine.items():
        path = OUT_DIR / f"cases_{engine}.json"
        path.write_text(json.dumps({"source": Path(sys.argv[1]).name, "engine": engine, "cases": items},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{path.name}: {len(items)} cases, {sum(len(i['actions']) for i in items)} actions")


if __name__ == "__main__":
    main()
