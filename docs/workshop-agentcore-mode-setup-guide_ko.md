# 워크샵 실습: AgentCore Harness 운영 모드 설정 (자동 조치 vs 수동 가이드)

> **이 실습의 목표**
> Bedrock AgentCore Harness에서 각 장애 유형을 **"AI DBOps가 자동으로 조치(사후 리포트)"**
> 로 둘지, **"자동 조치하지 말고 조치 가이드만 받고 내가 직접 조치(수동)"** 로 둘지를
> **직접 설정하는 방법**을 익힙니다.
>
> 핵심은 특정 장애가 "자동으로 조치되는 장애"라고 정해져 있는 것이 아니라,
> **운영자가 장애의 민감도를 판단해서 방침을 설정한다**는 점입니다. 이 실습은 그
> 설정을 AgentCore Harness에서 어떻게 하는지를 손으로 해보는 것입니다.

---

## 1. 두 가지 운영 방침

| 방침 | 언제 선택하나 | Agent 동작 | 받는 리포트 |
|------|--------------|-----------|-------------|
| **auto_execute** (자동 조치) | "이 장애는 사람 개입 없이 알아서 처리해도 된다" | 진단 → Policy 검증 → **조치 실행** → Before/After 검증 | **사후 조치 리포트** (문제·조치·결과) |
| **report_only** (수동 가이드) | "이 장애는 민감하니 내가 직접 조치하겠다" | 진단만 수행, **조치 미실행** | **조치 가이드 리포트** (문제·권고 SQL·검증·롤백) |

> 실제 운영에서 어떤 장애를 어느 방침으로 둘지는 **전적으로 운영자(조직)의 판단**입니다.
> 워크샵에서는 두 방침을 모두 체험하도록 홀수 케이스는 auto_execute, 짝수 케이스는
> report_only 로 설정해봅니다 (`config/workshop_case_modes.yaml`).

---

## 2. 설정하는 3가지 방법

AgentCore Harness에서 운영 모드를 설정하는 방법은 세 가지이며, 실습에서 모두 다뤄봅니다.

### 방법 1 — 전역 기본 모드 (config 파일)
가장 단순한 방법. `ai-agent/config/operation_modes.yaml`의 `active_mode`를 바꾸면
Harness가 처리하는 **모든 장애의 기본 방침**이 바뀝니다.

```yaml
# ai-agent/config/operation_modes.yaml
active_mode: "report_only"   # 기본값. 자동 실행 실습 시 "auto_execute"로 변경
```

- 실습: 이 값을 `report_only`로 바꾸고 CPU 케이스(01)를 감지시키면, Agent가 조치하지
  않고 가이드 리포트만 생성하는 것을 확인합니다. 다시 `auto_execute`로 바꾸면 조치까지
  수행합니다.

### 방법 2 — 케이스별 런타임 override (Harness 호출 시)
`operation_modes.yaml`의 `runtime_override: true` 덕분에, Harness를 호출할 때
`input.mode`로 **그 호출에 한해** 방침을 지정할 수 있습니다. 전역 기본과 무관하게
케이스마다 다르게 둘 수 있습니다.

```python
# Lambda(invoke_harness.py)가 EventBridge 알람에서 케이스 번호를 추출하여 호출
invoke_harness(input={
    "db_identifier": "workshop-aurora-mysql",
    "case_number": "07",
    "mode": "auto_execute",     # 이 호출에 한해 자동 조치
})
```

- 실습: 같은 Agent에 케이스 07은 `auto_execute`, 케이스 08은 `report_only`로 각각
  호출하여, **하나의 Harness가 케이스별로 다르게 동작**하는 것을 확인합니다.

### 방법 3 — 워크샵 오버레이 매핑 (케이스→모드 자동 결정)
`config/workshop_case_modes.yaml`의 `case_mode_map`을 Lambda가 읽어, 감지된 케이스
번호에 따라 방법 2의 `mode`를 **자동으로** 채웁니다. 운영자가 "이 장애 유형은 이 방침"
이라고 매핑표로 관리하는 실제 운영 방식에 가깝습니다.

```yaml
# config/workshop_case_modes.yaml (발췌)
case_mode_map:
  "07": { practice_mode: auto_execute, ... }   # 블로킹 체인 → 자동 조치 체험
  "08": { practice_mode: report_only,  ... }   # 데드락 → 수동 가이드 체험
```

---

## 3. 실습 시나리오 (권장 순서)

배포 완료 후 10개 장애가 **자동·지속 발생 중**인 상태에서 진행합니다
(부하 생성기가 상시 장애를 만들고 있으므로, 참가자는 진단·설정에 집중).

1. **관찰**: Grafana / CloudWatch Database Insights에서 10개 장애가 진행 중임을 확인.
2. **방법 1 실습(전역)**: `active_mode: report_only`로 두고 홀수 케이스(예: 01 CPU)를
   Agent에 진단 요청 → **가이드 리포트만** 나오는 것 확인.
3. **방법 2 실습(런타임)**: 같은 케이스를 `input.mode="auto_execute"`로 호출 →
   Agent가 **조치까지 수행**하고 **사후 리포트**를 주는 것 확인.
4. **방법 3 실습(오버레이)**: `workshop_case_modes.yaml` 매핑을 활성화하고 홀수=자동,
   짝수=수동으로 케이스들을 감지시켜, 케이스별로 동작이 갈리는 것을 확인.
5. **판단 실습**: 참가자가 스스로 "우리 조직이라면 이 장애를 어느 방침으로 둘까?"를
   토론하고 매핑을 바꿔봅니다. (예: 데드락(08)은 앱 로직 수정이 필요하니 report_only가
   타당, HLL(09)은 정형 조치라 auto_execute 후보 등)

---

## 4. 두 방침의 리포트 결과물 비교

### auto_execute — 사후 조치 리포트 (예: 07 Lock Blocking Chain)
```
[사후 조치 리포트]
- 문제: workshop_07.accounts id=1 행을 두고 블로킹 체인 발생
        (블로커 thread 123가 대기자 2개를 차단)
- 판단 근거: performance_schema.data_lock_waits 관계 그래프,
             CloudWatch RowLockTime 상승
- 수행 조치: KILL 123 (블로킹 세션 종료) — Policy Engine HIGH-risk 승인 규칙 통과
- 검증(Before/After): 대기 세션 2 → 0, RowLockTime 정상화
- 추가 권고: 애플리케이션 트랜잭션 홀딩 시간 단축
```

### report_only — 수동 조치 가이드 리포트 (예: 08 Deadlock)
```
[조치 가이드 리포트]
- 문제 식별: workshop_08.ledger에서 순환 대기 데드락 반복 발생
- 판단 근거: SHOW ENGINE INNODB STATUS의 LATEST DETECTED DEADLOCK,
             CloudWatch Deadlocks 카운트 증가
- 권고 조치(직접 실행):
    * 두 트랜잭션의 잠금 획득 순서를 (id 오름차순 등) 통일
    * 트랜잭션 범위 축소, 재시도 로직 추가
- 조치 전 검증: SHOW ENGINE INNODB STATUS로 victim/양쪽 SQL 확인
- 위험도: HIGH (애플리케이션 로직 변경 동반)
- 롤백: 애플리케이션 배포 롤백 절차 참조
※ 이 케이스는 자동 조치하지 않았습니다 — 운영자가 직접 조치하세요.
```

---

## 5. 실습에서 배우는 핵심

- AgentCore Harness의 동작(자동 조치 vs 가이드)은 **코드가 아니라 설정으로 제어**된다.
- 같은 Agent라도 **장애 유형별로 다른 방침**을 줄 수 있다 (런타임 override / 오버레이 매핑).
- 방침 선택은 기술이 아니라 **운영 판단** — 조치의 위험도·되돌릴 수 있는지·앱 변경 동반
  여부 등을 근거로 운영자가 결정한다.
- Policy Engine(`policy/action_policy.yaml`)은 auto_execute 라도 위험 조치를 무분별하게
  실행하지 않도록 Risk 등급별 승인 규칙으로 한 번 더 방어한다.

---

## 6. 관련 파일

| 파일 | 역할 |
|------|------|
| `config/operation_modes.yaml` | 두 모드 정의 + 전역 active_mode + runtime_override 스위치 |
| `config/workshop_case_modes.yaml` | 워크샵 케이스→모드 실습 매핑 (홀=auto / 짝=guide) |
| `policy/action_policy.yaml` | auto_execute 시 Risk 등급별 승인 규칙 |
| `lambda/invoke_harness.py` | EventBridge 알람 → 케이스 번호 추출 → mode 결정 → Harness 호출 |
| `harness-project/template.yaml` | Harness 정의 (모델·프롬프트·Gateway 도구) — `harness-project/deploy.sh` 또는 통합 콘솔 "AI 스택 배포"로 배포 |
