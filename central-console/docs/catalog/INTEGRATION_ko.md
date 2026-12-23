# 통합 안내 (리드용) — service/http 배선

기존 파일은 **수정하지 않았다**. `diagnostic_catalog.py` 한 파일 복사 + 별도 함수 import 만으로 붙는다.

## 1. 배치

    central-console/dbops_console/diagnostic_catalog.py   <- dbops_console_catalog/diagnostic_catalog.py
    central-console/data/diagnostic_action_catalog.json   <- data/diagnostic_action_catalog.json

데이터 탐색 순서: 인자 `data_file` -> env `AIOPS_DIAGNOSTIC_CATALOG_FILE`
-> `<repo>/central-console/data/diagnostic_action_catalog.json` -> `<repo>/data/...`

## 2. Service.state 섹션

    from dbops_console import diagnostic_catalog

    state["diagnostic_catalog"] = diagnostic_catalog.state_section(repo)
    # {"status","items","counts","notes","source"}
    # status: "ok" | "unavailable" (데이터 결함 시에도 예외를 던지지 않는다)

선택 엔진 안내가 필요하면 `state_section(repo, engine=selected_engine)`.
`counts["selected_engine"] = {"engine_key","activity_count","by_display_class"}` 가 붙는다.

## 3. 상세 엔드포인트

    # GET /api/activities/<action_id>
    body = diagnostic_catalog.detail(repo, action_id)
    if body is None:
        return 404
    return body            # {"activity": {...}}

## 4. #policies pane 안내(두 축 분리)

    diagnostic_catalog.policy_crosswalk(repo)
    # {"live_policy": {policy_file, item_count, by_engine{engine:{policy_items,editable,document_activities}}, axis},
    #  "document_activities": {total, axis, revision},
    #  "separation_note": "..."}

`console_policy` 는 경로로 import 만 하며 수정하지 않는다. 이미 로드한 모듈이 있으면
`console_policy_module=` 로 주입해 중복 로드를 피할 수 있다.

## 5. summary item 필드 (#activities 목록)

`action_id, engine, engine_key, case_id, case_title, title, action, entry_kind,
support{display_class, display_label_ko, raw_stage, derivation, source, is_live_judgement},
source_slides, detail_endpoint`

`detail_endpoint` 는 `/api/activities/<action_id>` 형식으로 데이터에 이미 들어 있다.

## 6. 계약·안전 성질 (테스트로 고정)

- 쓰기 경로 없음: 모듈 본문에 `open(`/`write_text`/`subprocess`/`require_action_allowed` 없음(테스트로 검사)
- fail-closed: 깨진 JSON·필수 필드 누락·중복 action_id·items 타입 오류·counts 불일치·
  디렉터리 경로 모두 `CatalogUnavailable` 로 수렴하고 `state_section` 은 `status="unavailable"` 유지
  -> `/api/state` 전체가 500 이 되지 않는다
- 캐시: 경로+mtime+size 키, 같은 경로의 이전 revision 키는 적재 시 제거(무한 누적 없음)
- `source_info()` 는 로컬 절대경로를 내보내지 않는다(파일명·sha256·슬라이드 수만)

## 7. UI 표기 시 주의

- `support`/`historical_support` 는 **2026-10-25 문서 기준**이다. 현재 실행 가능 판정으로 쓰면 안 된다.
- 실제 실행 가능 여부는 `security.console_policy.catalog()` 결과만으로 표시한다.
- 문서상 실행단계 6건 중 현재 정책 카탈로그와 연결이 확인된 것은 3건뿐이다
  (`data/live-linkage-verification.json` 의 `policy_tool_link_confirmed`). 나머지는 미확인으로 두고
  실행 가능으로 승격하지 않는다.