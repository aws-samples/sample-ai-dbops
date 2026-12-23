"""배포 도구 공용 오류. 실패는 항상 '다음에 무엇을 하라'까지 담는다(조용한 성공 금지)."""


class DeployError(Exception):
    """운영자에게 그대로 보여줄 수 있는 실패."""

    def __init__(self, code, message, remedy=""):
        self.code, self.message, self.remedy = code, message, remedy
        super().__init__(message)

    def render(self):
        text = "ERROR[" + self.code + "] " + self.message
        if self.remedy:
            text += "\n  조치: " + self.remedy.replace("\n", "\n        ")
        return text


class OfflineRefused(DeployError):
    """오프라인 모드에서 외부 호출(aws/kubectl/docker/openssl)을 시도한 경우."""

    def __init__(self, argv):
        super().__init__(
            "offline_refused",
            "오프라인 검증 모드에서는 외부 명령을 실행하지 않습니다: " + " ".join(argv[:3]),
            "클라우드 접근이 가능한 환경에서 --offline 없이 다시 실행하세요.",
        )
