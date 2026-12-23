"""Bounded, collision-safe temp dir for test_platform_integration.py only (opt-in).

test_platform_integration.py was using tempfile.TemporaryDirectory() directly,
which gives a random path every run - fine for isolation, but it means the
one subprocess.run() argv this test produces (via ui.run_case) can never be
pinned to an exact literal path for a reviewed-child-policy entry.

This helper does NOT touch tests/fixture_paths.py (shared helper, left
unchanged per review instruction) - it is a separate, narrowly-scoped file
used by this one test only.

Contract:
  - DBOPS_FIXTURE_ROOT unset -> identical behavior to before (real
    tempfile.TemporaryDirectory(), random name, caller-owned cleanup).
    "Nothing changes by default."
  - DBOPS_FIXTURE_ROOT set -> deterministic path under
    realpath(DBOPS_FIXTURE_ROOT)/platform_integration/<sanitized scope>.
    Created with mkdir(..., exist_ok=False): if a leftover directory from a
    previous run or a concurrent run already occupies that exact path, this
    raises instead of reusing/merging it - no silent reuse of stale
    artifacts, no implicit concurrent-collision tolerance. No rmtree of
    anything this call did not itself mkdir.
  - On exit, only the directory this context manager created is removed
    (rmtree scoped to that single leaf path) - never a shared parent.

리드 3차 지적 수정 사항 (이전 "수정"이 실제로는 미해소였음 - 직접 정독으로 발견):
  (P1) root 가 ~/.aki/tmp 하위인지 확인 - 유지(이미 존재, 변경 없음).
  (P2) root/leaf containment 확인 - 유지(이미 존재, 변경 없음).
  (P3) dot-only scope 거부 - 유지(이미 존재, 변경 없음).
  (P-순서버그, 신규 수정) 구버전은 L81 에서 folder.parent.mkdir(parents=True,
      exist_ok=True) 로 **부모 디렉터리를 먼저 실제로 생성한 뒤** L84 에서
      containment 를 확인했다 - 즉 containment 검사 전에 이미 파일시스템 쓰기가
      일어날 수 있었다(부모 경로가 symlink 로 경계를 벗어나는 경우, 그 벗어난
      위치에 실제로 mkdir -p 가 수행된 뒤에야 거부됨 - 쓰기 자체는 막지 못함).
      수정: resolve() 는 존재하지 않는 경로에도 동작하므로(비-strict 모드,
      존재하는 선행 구간까지만 symlink 해석 + 나머지는 문자열 결합) mkdir 를
      전혀 호출하지 않고 parent.resolve() 로 경로만 계산 -> containment 확인
      -> 통과해야만 비로소 parent.mkdir() 호출 -> leaf.resolve() 재계산 ->
      containment 재확인 -> 통과해야만 leaf.mkdir(exist_ok=False) 호출.
      이제 어떤 mkdir 호출도 그 직전 containment 확인을 통과하기 전에는
      실행되지 않는다(쓰기-전-검사 순서 보장).
"""
import contextlib
import os
import re
import shutil
import tempfile
from pathlib import Path

_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
_ALLOWED_TMP_BASE = (Path.home() / ".aki" / "tmp").resolve()


def _sanitize(text):
    cleaned = _SAFE.sub("_", str(text)).strip("_") or "scope"
    if cleaned.strip(".") == "":  # "..", ".", "...", 등 - 점(dot)만으로 된 문자열 거부
        cleaned = "scope"
    return cleaned


def _require_contained(root_resolved, candidate_resolved, what):
    """candidate_resolved 가 root_resolved 하위에 실제로 있는지 확인 - symlink 를 통한
    경계 밖 탈출을 **쓰기(mkdir) 이전에** 거부한다. candidate 는 아직 존재하지 않을 수
    있다(Path.resolve() 는 비-strict 모드로 존재하지 않는 경로도 계산 가능)."""
    try:
        candidate_resolved.relative_to(root_resolved)
    except ValueError:
        raise RuntimeError(
            "platform_bounded_tmp: resolved %s %s escapes resolved root %s "
            "(symlink or traversal) - refusing to create (write-before-check 금지)"
            % (what, candidate_resolved, root_resolved))


@contextlib.contextmanager
def bounded_tmp(scope):
    root = os.environ.get("DBOPS_FIXTURE_ROOT")
    if not root:
        with tempfile.TemporaryDirectory() as d:
            yield d
        return

    root_resolved = Path(root).resolve()
    if not (root_resolved == _ALLOWED_TMP_BASE or _ALLOWED_TMP_BASE in root_resolved.parents):
        raise RuntimeError(
            "platform_bounded_tmp: DBOPS_FIXTURE_ROOT(%s) is not under %s - refusing to use "
            "as a bounded tmp root (~/.aki/tmp 하위 강제)" % (root_resolved, _ALLOWED_TMP_BASE))

    folder = root_resolved / "platform_integration" / _sanitize(scope)

    # 1) parent 를 아직 mkdir 하지 않은 채로 resolve() 만 하여 containment 를 먼저 확인한다
    #    (존재하지 않는 경로라도 resolve() 는 동작 - 존재하는 선행 구간의 symlink 만 해석됨).
    parent_resolved = folder.parent.resolve()
    _require_contained(root_resolved, parent_resolved, "parent")
    # 2) 확인을 통과한 뒤에만 실제로 parent 디렉터리를 만든다.
    parent_resolved.mkdir(parents=True, exist_ok=True)

    # 3) parent 생성 이후 leaf 경로를 다시 resolve() 하여(이제 parent 가 존재하므로
    #    symlink 여부가 확정적으로 해석됨) 한 번 더 containment 를 확인한다.
    leaf_resolved = folder.resolve()
    _require_contained(root_resolved, leaf_resolved, "leaf")

    # 4) 두 번의 확인을 모두 통과해야만 비로소 leaf 를 생성한다 - 원자적,
    #    leftover/concurrent collision 시 raise(재사용 금지).
    folder.mkdir(exist_ok=False)
    try:
        yield os.fspath(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=False)  # only this leaf, never the shared parent
