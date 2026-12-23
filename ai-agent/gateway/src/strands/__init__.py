"""
Lambda 패키지용 strands 스텁.

기존 tools/*.py 는 Strands Agents 의 @tool 데코레이터를 사용합니다.
Gateway Lambda 에서는 함수를 직접 호출하므로 Strands SDK 가 필요 없고,
데코레이터를 원본 함수를 그대로 반환하는 no-op 으로 대체합니다.
"""


def tool(func=None, **_kwargs):
    """@tool / @tool(...) 두 형태 모두 지원하는 no-op 데코레이터."""
    if func is None:
        return lambda f: f
    return func
