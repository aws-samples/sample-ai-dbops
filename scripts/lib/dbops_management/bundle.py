"""이미지 빌드 컨텍스트(소스 번들) 구성. 허용목록만 담고 상태·비밀은 절대 담지 않는다.

입력은 상위가 스테이징한 원본 트리(dbops-ui-ai-20261105/<edition>/) 다.
원본을 수정하지 않고 '읽어서 복사' 만 한다(원본 덮어쓰기·git 커밋 없음).

허용목록은 콘솔이 --repo 아래에서 '실제로 읽는 경로' 에서 역산했다(근거: dbops_console):
  server.py/collection.py/worker.py → custom-metrics/monitoring-config.yaml
  settings.py                        → config.yaml(Production), deploy.sh,
                                       ai-agent/config/ai-trigger-rules.yaml,
                                       ai-agent/trigger/config.py
  apply_config.py/worker.py          → scripts/*.py, scripts/*.sh, scripts/lib/**
  custom_scripts.py/apply_config.py  → custom-metrics/redis/redis-custom-metrics.lua
  ai_bridge.py                       → ai-agent/security/console_policy.py,
                                       ai-agent/security/human_only_guard.py,
                                       ai-agent/tools/execution_journal.py
  server.py                          → central-console/web/{index.html,app.js,styles.css}
  diagnostic_catalog.py              → central-console/data/diagnostic_action_catalog.json
                                       (진단·조치 전체 목록 286건. 없으면 UI 가 unavailable 로 떨어진다)
  platform_health.py                 → 플랫폼 상태(EKS/Prometheus) 화면. AmpQueryClient 를
                                       재사용하는 고정 읽기 질의이며, 모듈이 없으면 상태
                                       화면이 사라지므로 필수 목록에 둔다
  settings.py                        → dbops_console/notification_threshold/{__init__,addressing,
                                       specs}.py. SNS/Bedrock 임계치 주소지정·스펙을 읽는 하위
                                       패키지다. ALLOW 의 glob 은 디렉터리별 비재귀라
                                       dbops_console/*.py 로는 잡히지 않으므로 파일명을 정확히
                                       열거하고, 빠지면 임계치 설정 화면이 실패하므로 필수
                                       목록에 둔다
  settings.py                        → ai-agent/setup/deploy-trigger.sh. 설정 화면의
                                       notifications.report_topic_arn 행이 이 파일에서
                                       REPORT_TOPIC_ARN 토큰을 확인한다(settings.SOURCE_REFS).
                                       ai-agent/setup 에는 배포·정리 스크립트와 IAM 문서가
                                       함께 있으므로 디렉터리 전체를 열지 않고 이 파일명만
                                       정확히 허용한다. 빠지면 이미지 안에서 SNS 보고 토픽
                                       설정이 UNWIRED 로 잠기므로 필수 목록에 둔다
settings.variant() 는 config.yaml 존재로 Production/Workshop 을 판별한다 →
Workshop 번들에 config.yaml 이 섞이면 변종 오판이 생기므로 아래에서 명시적으로 막는다.
"""
import fnmatch
import hashlib
import shutil

from .errors import DeployError

DIAGNOSIS_REL = "central-console/dbops_console/diagnosis.py"
CATALOG_REL = "central-console/data/diagnostic_action_catalog.json"
HEALTH_REL = "central-console/dbops_console/platform_health.py"
NOTIFICATION_DIR = "central-console/dbops_console/notification_threshold"
NOTIFICATION_RELS = (
    NOTIFICATION_DIR + "/__init__.py",
    NOTIFICATION_DIR + "/addressing.py",
    NOTIFICATION_DIR + "/specs.py",
)
TRIGGER_SETUP_REL = "ai-agent/setup/deploy-trigger.sh"
CLOUDWATCH_SCOPE_REL = "installer/scripts/lib/dbops_cloudwatch_scope.py"

# (상대 디렉터리, 파일 glob) 허용목록. 여기 없는 경로는 이미지에 들어가지 않는다.
ALLOW = (
    ("", "config.yaml"),
    ("", "config.example.yaml"),
    ("", "deploy.sh"),
    ("central-console", "console.py"),
    ("central-console", "README_ko.md"),
    ("central-console/dbops_console", "*.py"),
    # SNS/Bedrock 임계치 하위 패키지. 비재귀 glob 이라 상위 *.py 로는 잡히지 않고,
    # 임의 파일이 섞이지 않도록 파일명을 정확히 지정한다.
    ("central-console/dbops_console/notification_threshold", "__init__.py"),
    ("central-console/dbops_console/notification_threshold", "addressing.py"),
    ("central-console/dbops_console/notification_threshold", "specs.py"),
    # 진단·조치 전체 목록(286건) 데이터. 임의 JSON 을 열지 않기 위해 파일명을 정확히 지정한다.
    ("central-console/data", "diagnostic_action_catalog.json"),
    # 인시던트 조사 백엔드(피어 ai-agent/console). peer_incidents.SOURCES 와 일치시킨다
    ("ai-agent/console", "*.py"),
    ("ai-agent/workflow/src", "*.py"),
    ("ai-agent/harness-project/prompts", "ask.md"),
    ("central-console/web", "*.html"),
    ("central-console/web", "*.js"),
    ("central-console/web", "*.css"),
    # 중앙 관리 UI(피어 UI + 운영 메뉴 확장판, /peer/). 소스만 넣고 dist 는 이미지 빌드 단계에서 만든다.
    ("central-console/peer-web", "package.json"),
    ("central-console/peer-web", "package-lock.json"),
    ("central-console/peer-web", "vite.config.js"),
    ("central-console/peer-web", "index.html"),
    ("central-console/peer-web/src", "*.jsx"),
    ("central-console/peer-web/src", "*.js"),
    ("central-console/peer-web/src", "*.css"),
    ("central-console/peer-web/src/components", "*.jsx"),
    ("central-console/peer-web/src/pages", "*.jsx"),
    ("scripts", "*.py"),
    ("scripts", "*.sh"),
    ("scripts/lib", "*.sh"),
    # 콘솔 설정 화면이 읽는 단일 모듈(dbops_discovery_scope/assignments/target_exclusions 등)
    ("scripts/lib", "*.py"),
    # Publication imports the single installer-owned scope implementation in both editions.
    ("installer/scripts/lib", "dbops_cloudwatch_scope.py"),
    ("scripts/lib/dbops_daily", "*.py"),
    ("scripts/lib/dbops_intervals", "*.py"),
    ("scripts/lib/dbops_manual", "*.py"),
    ("scripts/lib/dbops_retirement", "*.py"),
    ("scripts/lib/dbops_autoscaler", "*.py"),
    ("custom-metrics", "*.yaml"),
    ("custom-metrics", "*.sql"),
    ("custom-metrics", "*.md"),
    ("custom-metrics/mysql", "*.yaml"),
    ("custom-metrics/mysql", "*.sql"),
    ("custom-metrics/mysql/sql-exporter", "*.yaml"),
    ("custom-metrics/postgresql", "*.yaml"),
    ("custom-metrics/postgresql", "*.sql"),
    ("custom-metrics/postgresql/ondemand-sql", "*.sql"),
    ("custom-metrics/oracle", "*.yaml"),
    ("custom-metrics/oracle/official", "*.yaml"),
    ("custom-metrics/sqlserver", "*.yaml"),
    ("custom-metrics/sqlserver", "*.sql"),
    ("custom-metrics/redis", "*.yaml"),
    ("custom-metrics/redis", "*.lua"),
    ("custom-metrics/redis/optional-external-diagnostics", "*.py"),
    ("custom-metrics/dynamodb", "*.yaml"),
    ("ai-agent/config", "*.yaml"),
    ("ai-agent/security", "*.py"),
    ("ai-agent/security", "*.yaml"),
    ("ai-agent/tools", "*.py"),
    ("ai-agent/policy", "*.py"),
    ("ai-agent/policy", "*.yaml"),
    ("ai-agent/promql", "*.yaml"),
    ("ai-agent/trigger", "*.py"),
    ("ai-agent/daily", "*.py"),
    ("ai-agent/db_logs", "*.py"),
    # settings.py 가 notifications.report_topic_arn 의 소비 근거로 읽는 리더 1건.
    # setup 디렉터리 전체를 열면 다른 배포 스크립트·IAM 문서까지 이미지에 들어가므로 파일명을 고정한다.
    ("ai-agent/setup", "deploy-trigger.sh"),
    ("prometheus", "*.yaml"),
    ("alerting", "*.yaml"),
    ("alerting/alert-rules", "*.yaml"),
    ("auto-discovery", "*.yaml"),
    ("auto-discovery", "*.sh"),
    ("auto-discovery/templates", "*.yaml"),
    ("exporters/mysql", "*.yaml"),
    ("exporters/postgresql", "*.yaml"),
    ("exporters/redis", "*.yaml"),
    ("exporters/sqlserver", "*.yaml"),
    ("exporters/dynamodb", "*.yaml"),
    ("adot", "*.yaml"),
)

# 허용목록을 통과해도 이 패턴이면 거부한다(이중 차단).
DENY = (
    "*__pycache__*",
    "*.pyc",
    "*.sqlite3",
    "*.sqlite3-journal",
    "*.pem",
    "*.key",
    "*.crt",
    "*.env",
    "*.env.*",
    "*/state/*",
    "*/.git/*",
    "*secret*",
    "*credential*",
    "*password*",
    "*connections.json",
)

# 없으면 콘솔 UI 가 기동 실패하거나 /api/state 가 깨지는 경로(근거는 모듈 docstring).
REQUIRED_COMMON = (
    "custom-metrics/monitoring-config.yaml",
    "custom-metrics/redis/redis-custom-metrics.lua",
    "custom-metrics/redis/console-scripts.yaml",
    "scripts/render-redis-lua.py",
    "scripts/lib/dbops_redis_scripts.py",
    CLOUDWATCH_SCOPE_REL,
    "central-console/console.py",
    "central-console/dbops_console/diagnostic_catalog.py",
    "central-console/dbops_console/platform_health.py",
    NOTIFICATION_RELS[0],
    NOTIFICATION_RELS[1],
    NOTIFICATION_RELS[2],
    "central-console/data/diagnostic_action_catalog.json",
    "central-console/web/index.html",
    "central-console/web/app.js",
    "central-console/web/styles.css",
    "central-console/peer-web/package.json",
    "central-console/peer-web/src/App.jsx",
    "ai-agent/config/ai-trigger-rules.yaml",
    "ai-agent/trigger/config.py",
    TRIGGER_SETUP_REL,
    "ai-agent/security/console_policy.py",
    "ai-agent/security/human_only_guard.py",
    "ai-agent/tools/execution_journal.py",
    "scripts/central-sync.sh",
    "scripts/deploy-custom-metrics.sh",
    "scripts/lib/dbops_daily/config.py",
)
REQUIRED_BY_EDITION = {
    # settings.variant(): config.yaml 이 있으면 production, 없으면 workshop
    "production": ("config.yaml", "deploy.sh"),
    "workshop": (),
}
FORBIDDEN_BY_EDITION = {"workshop": ("config.yaml",)}


def _denied(relative):
    lowered = relative.lower()
    return any(fnmatch.fnmatch(lowered, pattern) for pattern in DENY)


class Bundle:
    def __init__(self, source_root, entries, edition):
        self.source_root = source_root
        self.entries = entries  # [(상대경로, sha256)]
        self.edition = edition

    @property
    def hash(self):
        joined = "".join(path + ":" + digest + "\n" for path, digest in self.entries)
        return hashlib.sha256(joined.encode()).hexdigest()

    @property
    def manifest_text(self):
        return "".join(digest + "  " + path + "\n" for path, digest in self.entries)

    def paths(self):
        return [path for path, _ in self.entries]

    def has(self, relative):
        return relative in set(self.paths())


def collect(source_root, edition, require_diagnosis=True):
    """허용목록을 실제 트리에 적용해 번들 목록을 만든다(복사하지 않음)."""
    if not source_root.is_dir():
        raise DeployError(
            "source_missing",
            "스테이징된 소스 트리가 없습니다: " + str(source_root),
            "상위가 이식한 트리(예: dbops-ui-ai-20261105/workshop)를 --source 또는 MANAGEMENT_SOURCE 로 지정하세요.",
        )
    entries, seen = [], set()
    for directory, pattern in ALLOW:
        base = source_root / directory if directory else source_root
        if not base.is_dir():
            continue
        for path in sorted(base.glob(pattern)):
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(source_root).as_posix()
            if relative in seen or _denied(relative):
                continue
            seen.add(relative)
            entries.append((relative, hashlib.sha256(path.read_bytes()).hexdigest()))

    required = tuple(REQUIRED_COMMON) + REQUIRED_BY_EDITION.get(edition, ())
    missing = [item for item in required if item not in seen]
    if missing:
        raise DeployError(
            "bundle_incomplete",
            "콘솔이 읽는 필수 파일이 소스 트리에 없습니다(" + edition + "): " + ", ".join(missing),
            "스테이징 트리가 원본 저장소 전체인지 확인하세요. 이 파일이 빠지면 콘솔 기동 또는 /api/state·설정 화면이 실패합니다.",
        )
    forbidden = [item for item in FORBIDDEN_BY_EDITION.get(edition, ()) if item in seen]
    if forbidden:
        raise DeployError(
            "bundle_variant_conflict",
            "edition=" + edition + " 번들에 다른 변종의 파일이 섞였습니다: " + ", ".join(forbidden),
            "settings.variant() 는 config.yaml 존재로 Production/Workshop 을 판별합니다. 섞이면 설정 화면이 다른 변종으로 오판됩니다.\n"
            "소스 트리를 해당 edition 의 원본으로 맞추세요.",
        )
    if require_diagnosis and DIAGNOSIS_REL not in seen:
        raise DeployError(
            "diagnosis_backend_missing",
            "수동 AI 진단 백엔드(" + DIAGNOSIS_REL + ")가 소스 트리에 없습니다.",
            "diagnosis 백엔드 담당이 제공하는 모듈을 해당 경로에 두세요.\n"
            "모델/백엔드가 아직 없으면 manual_ai.enabled: false + disabled_reason 과 --allow-no-model 로 '수동 AI 미구성' 을 명시하세요(완료로 보고하지 않습니다).",
        )
    return Bundle(source_root, entries, edition)


def materialize(bundle, context_dir):
    """빌드 컨텍스트 디렉터리에 bundle/ 로 복사하고 매니페스트를 남긴다."""
    target = context_dir / "bundle"
    if target.exists():
        shutil.rmtree(target)
    for relative, _ in bundle.entries:
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bundle.source_root / relative, destination)
    (context_dir / "SOURCE_MANIFEST.sha256").write_text(bundle.manifest_text, encoding="utf-8")
    (context_dir / "BUNDLE_HASH").write_text(bundle.hash + "\n", encoding="utf-8")
    return target
