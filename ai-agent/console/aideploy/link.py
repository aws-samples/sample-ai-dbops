"""AI 스택 배포(aideploy): 콘솔의 AI 연결(server.BE)을 그 자리에서 바꾸는 단 하나의 곳.

server.py 의 main() 이 `state=globals()` 를 넘긴다. 이 파일만 다음 넷을 대입한다:
  state["BE"], state["AGENT_ERROR"], state["INFRA_PREFIX"], os.environ["INFRA_PREFIX"]
요청 처리기는 BE 를 요청마다 읽으므로 바꾼 값은 다음 요청부터 쓰인다. 콘솔을 다시 시작하지 않는다
(다시 시작하면 설치 작업이 죽고 모두 로그아웃된다).

언제 부르나: 시작할 때(기록된 접두사가 콘솔의 것과 다를 때 한 번), 배포 작업이 성공했을 때, 제거 작업이 시작·성공·실패했을 때,
"AI 연결 새로 고침"(POST reconnect), "이 콘솔로 가져오기"(POST recover). GET 요청에서는 부르지 않는다.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

HINT = " 'AI 장애 대응 › AI 스택 배포' 화면에서 배포 상태를 확인하세요."
FAILED = "AI 인프라 연결에 실패했습니다. 환경 이름·리전·IAM 권한과 워크플로 배포 상태를 확인하세요."
NOT_DEPLOYED = "AI 스택이 배포되어 있지 않습니다."
NOT_CONFIGURED = "AI 에이전트가 아직 구성되지 않았습니다."      # server.py 가 AGENT_ERROR 가 없을 때 쓰는 문장


class Link:
    def __init__(self, state: dict, *, skip_agent: bool, clock=time.time):
        self.state = state
        self.skip_agent = bool(skip_agent)
        self.console_prefix = state["INFRA_PREFIX"]        # 콘솔이 시작할 때의 접두사 (host.json)
        self.checked_at = None                             # 마지막으로 연결을 다시 만든 시각
        self._clock = clock
        self._lock = threading.Lock()

    def backend(self):
        return self.state.get("BE")

    def connection(self) -> dict:
        """지금 연결 상태. 연결 객체의 모양을 믿지 않고 읽는다 (AWS 를 부르지 않는다)."""
        backend = self.backend()
        try:
            targets = len(getattr(backend, "targets", None) or [])
        except TypeError:
            targets = 0
        agent = getattr(backend, "agent", None)
        return {"ready": backend is not None, "targets": targets,
                "amp": bool(getattr(agent, "amp_endpoint", None)),
                "harness": bool(getattr(agent, "harness_arn", None)),
                "checked_at": self.checked_at}

    def add_hint(self) -> None:
        """AI 연결이 없을 때 다른 AI 화면의 안내 문장 끝에 이 화면을 가리키는 문장을 붙인다."""
        if self.skip_agent or self.backend() is not None:
            return
        text = self.state.get("AGENT_ERROR") or NOT_CONFIGURED
        if HINT not in text:
            self.state["AGENT_ERROR"] = text + HINT

    def reload(self, infra_prefix: str | None = None, disconnect: bool = False) -> dict:
        """접두사를 정하고 AI 연결을 다시 만든다 (disconnect 면 끊는다). 예외를 내지 않는다.

        → connection() 과 같은 dict. 다시 만들지 못했으면 "error": 예외 종류 이름, --skip-agent 면 "error": "agent_skipped".
        """
        with self._lock:
            if self.skip_agent:
                return {**self.connection(), "error": "agent_skipped"}
            state = self.state
            prefix = infra_prefix or self.console_prefix
            state["INFRA_PREFIX"] = prefix
            os.environ["INFRA_PREFIX"] = prefix          # 랩은 호출할 때 환경 변수를 읽는다
            self.checked_at = datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if disconnect:
                state["BE"], state["AGENT_ERROR"] = None, NOT_DEPLOYED + HINT
                return self.connection()
            try:
                backend = state["Backend"]()
            except (Exception, SystemExit) as error:     # main() 과 같은 범위. 문장은 남기지 않는다
                if state.get("BE") is None:
                    state["AGENT_ERROR"] = FAILED + HINT
                return {**self.connection(), "error": type(error).__name__}
            state["BE"], state["AGENT_ERROR"] = backend, None
            return self.connection()
