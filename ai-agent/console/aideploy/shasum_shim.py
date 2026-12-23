"""AI 스택 배포 작업의 `shasum`: 배포 스크립트가 쓰는 `shasum -a 256 <파일>…` 한 가지만 한다.

콘솔 호스트에는 shasum 이 없다 (설치 목록에 없다). 작업의 PATH 맨 앞 bin/shasum 이 이 파일을 실행하므로
어느 기계에서나 같은 코드가 돈다. 출력은 `<16진수 64자>  <파일>` (공백 두 칸) 으로, 스크립트의
`| cut -c1-12` 가 기대하는 모양이다. 다른 옵션이나 인자 모양은 종료 코드 2.

표준 라이브러리만 쓰고 다른 모듈을 import 하지 않는다: 작업 디렉터리의 libexec/ 로 복사되어 혼자 실행된다.
"""
import hashlib
import sys

USAGE = 2


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    files = argv[2:]
    if len(argv) < 3 or argv[0] != "-a" or argv[1] != "256" or any(not f or f.startswith("-") for f in files):
        sys.stderr.write("shasum (ai-deploy): 쓰는 법: shasum -a 256 <파일>…\n")
        return USAGE
    code = 0
    for path in files:
        try:
            line = f"{digest(path)}  {path}\n"
        except OSError as error:
            sys.stderr.write(f"shasum: {path}: {error.strerror or type(error).__name__}\n")
            code = 1
            continue
        sys.stdout.write(line)
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
