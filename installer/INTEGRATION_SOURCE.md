# Installer source and integration boundary

This directory preserves the monitoring installer from `AWS_AI_DBOPS_PRODUCTION`
at commit `bbca9ab`, including the local installer fixes and workshop assets
available on 2026-11-17. Runtime configuration and credential files are excluded.

The repository root came from the WORKSHOP repository, which has a separate Git
history. Its root deployment script, which created sample databases, is not in
this repository; this installer's `deploy.sh` configures monitoring for
existing databases. The root keeps collection definitions with the same
directory names as this tree: do not overlay the two trees.

The unified frontend imports `console/web/src/UnifiedInstaller.jsx`. The common
AI console BFF routes `/api/installer/*` to this installer's loopback backend.
Standalone CloudFront/SSM installer entry points remain available.
Run the standalone commands documented in this directory from `installer/`
(`cd installer` from the repository root). The unified launcher runs from the
repository root and supplies each module's own source and state paths.

The latest team scenario agent remains at `../ai-agent/`. This directory's
legacy AI monitoring integration is isolated. Deployment and cleanup check
resource ownership before touching shared-name AWS resources.

The daily parameter/schema change report collector (`monitoring.daily_reporting`)
is built, rendered and given its IAM policy from `../ai-agent/` (`daily/`,
`setup/`, `config/`), not from the legacy `ai-agent/` copy in this directory.

일일 변경 보고 수집기(`monitoring.daily_reporting`)의 이미지 빌드·매니페스트 렌더·IAM 정책은
저장소 루트 `../ai-agent/`(`daily/`, `setup/`, `config/`)를 씁니다. 이 디렉터리의 레거시
`ai-agent/` 사본은 쓰지 않습니다.
