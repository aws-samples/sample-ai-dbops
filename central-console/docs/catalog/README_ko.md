# full-catalog-patch — UI 읽기 전용 "진단·조치 전체 목록"

생성 폴더: `dbops-ui-ai-20261105/full-catalog-patch/` (이 폴더 밖은 쓰지 않았다)
source(문서 프로젝트)·staged repo·실제 repo 는 모두 **읽기만** 했다.

## 이것이 해결하는 것 / 하지 않는 것

- 한다: 문서 기준 활동 **286건 전체**를 ID·원문·근거·슬라이드 출처와 함께 UI 가 읽을 수
  있는 JSON + 읽기 전용 모듈로 제공한다.
- 하지 않는다: 실행 mode 정책 추가, 도구 구현, 권한 변경, `console_policy.py` 수정,
  web/서버 배선. **목록 복원은 기능 구현이 아니다.**

## 왜 UI 에서 "줄어든" 것처럼 보였나

두 숫자는 서로 다른 축이다.

| 축 | 내용 | 수치 |
| --- | --- | --- |
| 실행 모드 정책(기존 #policies) | 현재 코드가 실제로 실행할 수 있는 조치 | staged workshop 42건(postgresql 6·편집가능 5), production 61건(postgresql 15·편집가능 5) |
| 문서 기준 진단·조치 활동(신규 #activities) | 문서에 적힌 활동 전체 | 286건 |

UI 는 앞의 축만 읽고 있었다. 뒤의 축은 UI 에 **연결 자체가 없었다** — 대장이 줄어든 것이 아니다.
`postgresql 정책 12건` 은 2026-11-05 16:51:58 에 `console_policy.py` 가 수정되기 **이전** 스냅샷 숫자다
(수정 후 동일 함수 호출은 6건). 편집가능 5 는 두 시점 모두 같다.

## 수량 근거 (임의 증량·축소 없음)

- baseline 283 = PostgreSQL 65 / MySQL 62 / SQLServer 62 / Oracle 56 / Valkey_Redis 20 / DynamoDB 18
  (`inputs/<Engine>.json` 실측과 일치, `EXTENSION_LEDGER_CONTRACT.md` 의 434/174/283 보존 검사와 동일)
- 확장 신규 액션 3 = `MY-TS-027-X01`, `SS-TS-006-X01`, `DY-TS-EXT-001-X01` (별도 ID 공간)
- 기존 액션 개선 28건은 **새 항목이 아니라** 해당 baseline action_id 에 `improvements[]` 로 부착
- 합계 **286** = 283 + 3. cases 174 + case_extension 1

## 사용자 확인 기준 PPT 와의 0누락 대조

- 첨부 원본 `DBOPS_메트릭_로그_기반_트러블슈팅_Custom표시_20261025.pptx`
  sha256 `c7a6a6bbb17e429921d513758075eaa895d7c4413199575dd3be7a5258609758`, 385장 / 노트 367
- 이 파일은 `staging/troubleshooting-final/` 사본과 **byte 동일** → 최종 JSON 과 같은 빌드다.
  383~385쪽 누락 우려는 해당 없음(379~385 = 확장 3건 구간).
- PPT 본문+노트 XML 직접 파싱: action ID 286 vs 카탈로그 286,
  `missing_in_catalog=[]`, `missing_in_pptx=[]`, `zero_omission=true`,
  슬라이드 출처 없는 항목 0건.

## 표시 구분 (문서 기준 = historical)

| display_class | 라벨 | 건수 |
| --- | --- | --- |
| diagnosis_recommendation | 진단·권고 | 161 |
| customer_manual | 고객 직접 수행 / 플랫폼 미지원 | 93 |
| collection_only | 수집 근거만 | 26 |
| approval_execution | 승인 후 실행 | 4 |
| policy_automatic | 정책 자동 실행 가능 | 2 |

`support.is_live_judgement=false`, `historical_support.audit_is_live=false`,
`execution_linkage.live_policy_decision=null` — 문서 분류로 실행 가능을 주장하지 않는다.
자유 서술 지원단계 3건은 `raw_stage` 원문과 `derivation` 근거를 함께 남긴다.

## 파일

| 경로 | 내용 |
| --- | --- |
| `data/diagnostic_action_catalog.json` | 286 항목 카탈로그(생성물) |
| `data/source-manifest.json` | source 21개 파일 sha256/size + counts + PPT 대조 |
| `data/pptx-slide-index.json` | action/case → 슬라이드 번호 |
| `data/live-linkage-verification.json` | 항목ID별 현재 코드 배선 검증 |
| `data/recovery-provenance.json` | 사라진 구현 소스 추적 근거 |
| `dbops_console_catalog/diagnostic_catalog.py` | 읽기 전용 어댑터(이 파일만 통합) |
| `build_catalog.py` / `verify_live_linkage.py` | 재생성·재검증 스크립트 |
| `tests/test_diagnostic_catalog.py` | 계약·fail-closed 회귀 53건 |
| `forensics/` | pyc 헤더·심벌 대조 등 조사 스크립트 |

재생성: `python3 build_catalog.py` / 재검증: `python3 verify_live_linkage.py` /
테스트: `python3 -m pytest tests -q`