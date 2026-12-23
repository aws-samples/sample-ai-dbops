"""Validate storage changes shared by the wizard and addon apply operation."""
import re


def ensure_not_shrinking(volume, requested):
    current = volume["spec"]["resources"]["requests"]["storage"]
    units = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4}

    def size(value):
        match = re.fullmatch(r"([0-9]+)(Ki|Mi|Gi|Ti)", str(value))
        if not match:
            raise ValueError(f"Prometheus 디스크 용량을 확인할 수 없습니다: {value}")
        return int(match[1]) * units[match[2]]

    if size(requested) < size(current):
        raise ValueError(f"Prometheus 디스크는 축소할 수 없습니다. 현재 {current}, "
                         f"요청 {requested}. {current} 이상으로 설정하세요. 배포는 시작하지 않았습니다.")
