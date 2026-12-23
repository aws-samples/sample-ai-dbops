# ---------------------------------------------------------------------
# DBOps 중앙 관리 콘솔 + 수동 AI 진단 이미지
# ---------------------------------------------------------------------
# 빌드 컨텍스트는 배포 도구(scripts/lib/dbops_management/bundle.py)가 허용목록으로 만든 디렉터리다:
#   <context>/bundle/...              콘솔이 읽는 소스만(상태/비밀/.git 제외)
#   <context>/SOURCE_MANIFEST.sha256  파일별 sha256
#   <context>/BUNDLE_HASH             번들 해시(업그레이드 판정 기준)
# 직접 빌드할 때:
#   python3 scripts/lib/dbops_management/deploy.py render --config management.yaml --out-dir ./out
#   docker build --platform linux/amd64 -f ./out/build-context/Dockerfile -t dbops-console:dev ./out/build-context
#
# [주의] 이 작업에서는 docker build 를 실행하지 않았다(오프라인 산출물).
#        최초 빌드 시 1회 실제 검증이 필요하다(베이스 이미지/휠의 원격 존재 미검증).
#
# 보안 전제:
#   - 비루트(10001) 실행. 쓰기 가능한 경로는 마운트된 /state 와 /tmp 뿐(readOnlyRootFilesystem)
#   - 런타임 pip install 없음. 자격증명/비밀을 이미지에 넣지 않는다(IRSA + Secret 마운트)
#   - 콘솔은 0.0.0.0:8765 에 TLS 로만 바인드한다(기존 TLS guard 유지, 포트포워드 전용 인증서)
# ---------------------------------------------------------------------
# ── 1단계: 중앙 관리 UI(peer-web) 빌드 ─────────────────────────────
# dist 는 git 에 없다(.gitignore). 이미지 빌드마다 소스에서 다시 만든다.
FROM public.ecr.aws/docker/library/node:22-slim AS peer-web-build
WORKDIR /web
COPY bundle/central-console/peer-web/package.json bundle/central-console/peer-web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY bundle/central-console/peer-web/ ./
RUN npm run build && test -f dist/index.html

# ── 2단계: 콘솔 런타임 ─────────────────────────────────────────────
FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DBOPS_STATE_DIR=/state \
    DBOPS_IMAGE_BUNDLE=/app/bundle

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN python3 -m pip install --no-cache-dir --upgrade pip \
 && python3 -m pip install --no-cache-dir -r /app/requirements.txt \
 && python3 -m pip check

# 불변 소스 사본(이미지). 런타임은 이 사본을 /state/repo 로 해시 기반 동기화한다
COPY bundle /app/bundle
COPY SOURCE_MANIFEST.sha256 /app/SOURCE_MANIFEST.sha256
COPY BUNDLE_HASH /app/BUNDLE_HASH
# 빌드된 UI 를 번들에 넣고, /state/repo 동기화 대상이 되도록 매니페스트에 sha256 을 덧붙인다
COPY --from=peer-web-build /web/dist /app/bundle/central-console/peer-web/dist
RUN python3 -c "import hashlib,pathlib;b=pathlib.Path('/app/bundle');m=pathlib.Path('/app/SOURCE_MANIFEST.sha256');lines=[hashlib.sha256(f.read_bytes()).hexdigest()+'  '+f.relative_to(b).as_posix()+chr(10) for f in sorted((b/'central-console/peer-web/dist').rglob('*')) if f.is_file()];assert lines;m.write_text(m.read_text()+''.join(lines))"
COPY bootstrap.py /app/bootstrap.py
COPY entrypoint.sh /app/entrypoint.sh

RUN chmod 0555 /app/entrypoint.sh /app/bootstrap.py

USER 10001:10001
EXPOSE 8765
ENTRYPOINT ["/app/entrypoint.sh"]
