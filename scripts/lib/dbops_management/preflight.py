"""배포 전 읽기 전용 점검. 여기서 리소스를 만들거나 바꾸지 않는다.

판정 원칙:
  - FAIL 은 배포를 막는다(조치 문구 포함). '성공처럼 보이는 실패' 를 만들지 않는다
  - 확인 불가(권한/오프라인)는 PASS 가 아니라 SKIP 으로 남긴다 — 보고서에서 미확인으로 보인다
  - 이미 존재하는 리소스는 소유 태그/레이블이 우리 것일 때만 갱신 대상으로 본다
"""
import json

from .errors import DeployError, OfflineRefused

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"
#: '리소스가 없다' 는 응답만 '생성 예정' 으로 다룬다. 권한 거부·네트워크 오류는 그대로 FAIL.
ABSENT_MARKERS = ("nosuchentity", "notfound", "not found", "resourcenotfoundexception")
EBS_CSI = "ebs.csi.aws.com"
MANAGED_KINDS = ("serviceaccount/{sa}", "pvc/dbops-console-state", "service/dbops-console", "deployment/dbops-console", "configmap/dbops-console-config", "secret/dbops-console-admin", "secret/dbops-console-tls")


class Check:
    def __init__(self, name, status, detail="", remedy=""):
        self.name, self.status, self.detail, self.remedy = name, status, detail, remedy

    def line(self):
        mark = {PASS: "✅", FAIL: "❌", WARN: "⚠️ ", SKIP: "➖"}[self.status]
        text = mark + " " + self.name + (" — " + self.detail if self.detail else "")
        if self.status == FAIL and self.remedy:
            text += "\n      조치: " + self.remedy.replace("\n", "\n            ")
        return text


class Report:
    def __init__(self):
        self.checks = []

    def add(self, name, status, detail="", remedy=""):
        self.checks.append(Check(name, status, detail, remedy))
        return self.checks[-1]

    @property
    def failures(self):
        return [check for check in self.checks if check.status == FAIL]

    @property
    def skipped(self):
        return [check for check in self.checks if check.status == SKIP]

    def text(self):
        return "\n".join("   " + check.line() for check in self.checks)

    def raise_if_failed(self):
        if self.failures:
            first = self.failures[0]
            raise DeployError(
                "preflight_failed",
                "사전 점검 " + str(len(self.failures)) + "건 실패: " + first.name + " — " + first.detail,
                first.remedy or "위 점검 결과를 해결한 뒤 다시 실행하세요.",
            )


class Preflight:
    """runner 만 교체하면 오프라인/테스트에서 같은 코드로 돌아간다."""

    def __init__(self, config, runner, offline=False, create_iam=False, create_storageclass=False):
        self.config, self.runner, self.offline = config, runner, offline
        # 운영자가 명시한 생성 의도만 '없음' 을 FAIL 에서 WARN(생성 예정) 으로 바꾼다.
        self.create_iam, self.create_storageclass = create_iam, create_storageclass
        self.report = Report()
        self.existing = {}
        self.will_create = []
        #: model() 이 GetInferenceProfile 로 확인한 목적지 파운데이션 모델 ARN(미확인이면 None)
        self.verified_model_arns = None

    @staticmethod
    def _looks_absent(exc):
        text = (str(getattr(exc, "message", "")) + " " + str(getattr(exc, "remedy", "") or "")).lower()
        return any(marker in text for marker in ABSENT_MARKERS)

    def _json(self, argv, name, remedy, absent_ok=None):
        """읽기 전용 호출. 오프라인이면 SKIP, 실패면 FAIL 로 보고하고 None 을 돌려준다.

        absent_ok 가 주어지면 '리소스가 없다' 는 응답만 WARN(생성 예정) 으로 낮춘다 —
        권한 거부·시간초과·해석 실패는 여전히 FAIL 이다(fail closed).
        """
        try:
            result = self.runner.run(argv)
        except OfflineRefused:
            self.report.add(name, SKIP, "오프라인 검증 모드 — 클라우드 확인 안 함")
            return None
        except DeployError as exc:
            if absent_ok and self._looks_absent(exc):
                self.report.add(name, WARN, "없음 — " + absent_ok)
                self.will_create.append(name)
                return None
            self.report.add(name, FAIL, exc.message, exc.remedy or remedy)
            return None
        try:
            return json.loads(result.out) if result.out.strip() else {}
        except ValueError:
            self.report.add(name, FAIL, argv[0] + " 출력을 JSON 으로 해석할 수 없습니다.", remedy)
            return None

    # ── 도구 ────────────────────────────────────────────────────────
    def tools(self, need_docker=False):
        needed = ["aws", "kubectl", "openssl"] + (["docker"] if need_docker else [])
        missing = [tool for tool in needed if not self.runner.available(tool)]
        if missing:
            self.report.add(
                "CLI 도구", FAIL, "없는 도구: " + ", ".join(missing),
                "이 도구는 CLI 를 설치하지 않습니다. AWS CloudShell 에서 실행하거나 직접 설치하세요"
                + (" (docker 는 CloudShell 에서 사용 가능합니다)." if "docker" in missing else "."),
            )
        else:
            self.report.add("CLI 도구", PASS, ", ".join(needed) + " 확인")

    # ── 자격증명 / 계정 ──────────────────────────────────────────────
    def identity(self):
        document = self._json(["aws", "sts", "get-caller-identity", "--output", "json"], "AWS 자격증명(sts)", "aws configure 또는 CloudShell 로그인 상태를 확인하세요.")
        if document is None:
            return
        account = document.get("Account")
        if account != self.config["account_id"]:
            self.report.add("AWS 계정 일치", FAIL, "현재 자격증명 계정 " + str(account) + " ≠ 설정 account_id " + self.config["account_id"], "다른 계정에 배포되지 않도록 중단했습니다. 프로파일/리전을 확인하세요.")
        else:
            self.report.add("AWS 계정 일치", PASS, account + " (" + str(document.get("Arn", ""))[:80] + ")")

    # ── EKS 클러스터 + kubectl 컨텍스트 ──────────────────────────────
    def cluster(self):
        document = self._json(
            ["aws", "eks", "describe-cluster", "--name", self.config["eks_cluster_name"], "--region", self.config["region"], "--output", "json"],
            "EKS 클러스터",
            "클러스터 이름/리전을 확인하세요. 이 도구는 클러스터를 만들지 않습니다.",
        )
        if document is None:
            return None
        cluster = document.get("cluster", {})
        arn, status = cluster.get("arn"), cluster.get("status")
        if arn != self.config.cluster_arn:
            self.report.add("EKS ARN 일치", FAIL, "실제 " + str(arn) + " ≠ 기대 " + self.config.cluster_arn, "account_id/region/eks_cluster_name 를 실제 클러스터와 일치시키세요.")
            return cluster
        if status != "ACTIVE":
            self.report.add("EKS 클러스터 상태", FAIL, "status=" + str(status), "ACTIVE 상태가 아닌 클러스터에는 배포하지 않습니다.")
            return cluster
        self.report.add("EKS ARN 일치", PASS, arn)
        return cluster

    def kube_context(self, cluster):
        document = self._json(["kubectl", "config", "view", "--minify", "--output", "json"], "kubectl 컨텍스트", "aws eks update-kubeconfig --name <cluster> --region <region> 로 컨텍스트를 맞추세요.")
        if document is None:
            return
        contexts = document.get("contexts") or []
        clusters = document.get("clusters") or []
        name = contexts[0].get("name", "") if contexts else ""
        cluster_name = clusters[0].get("name", "") if clusters else ""
        endpoint = (clusters[0].get("cluster") or {}).get("server", "") if clusters else ""
        expected_arn = self.config.cluster_arn
        matches = expected_arn in (name, cluster_name)
        if not matches and cluster and cluster.get("endpoint"):
            matches = endpoint.rstrip("/") == cluster["endpoint"].rstrip("/")
        if not matches:
            self.report.add(
                "kubectl 컨텍스트 일치", FAIL,
                "현재 컨텍스트(" + (name or "없음") + ")가 " + expected_arn + " 가 아닙니다.",
                "aws eks update-kubeconfig --name " + self.config["eks_cluster_name"] + " --region " + self.config["region"] + " 를 실행하거나, --kubeconfig 를 올바른 파일로 지정하세요.",
            )
        else:
            self.report.add("kubectl 컨텍스트 일치", PASS, name or endpoint)

    # ── 네임스페이스 / StorageClass ─────────────────────────────────
    def namespace(self):
        document = self._json(
            ["kubectl", "get", "namespace", self.config["namespace"], "--output", "json"],
            "네임스페이스 존재", "이 도구는 네임스페이스를 만들지 않습니다. 기존 모니터링 네임스페이스를 지정하세요.",
        )
        if document:
            self.report.add("네임스페이스 존재", PASS, self.config["namespace"])

    def storage(self):
        name = self.config["storage_class"]
        document = self._json(
            ["kubectl", "get", "storageclass", name, "--output", "json"], "StorageClass 존재",
            "존재하는 StorageClass 이름을 storage_class 에 지정하세요(이 도구는 만들지 않습니다).",
            absent_ok=("--create-storageclass 로 apply 에서 생성 예정(" + name + ", provisioner=" + EBS_CSI + ")"
                       if self.create_storageclass else None),
        )
        if document is None and self.create_storageclass:
            # 만들 예정이어도 CSI 드라이버가 없으면 PVC 가 Pending 으로 남는다 → 여기서 막는다.
            self._csi_driver_present(EBS_CSI)
            return
        if not document:
            return
        provisioner = document.get("provisioner", "")
        self.report.add("StorageClass 존재", PASS, name + " (provisioner=" + provisioner + ")")
        drivers = self._json(["kubectl", "get", "csidrivers", "--output", "json"], "CSI 드라이버 설치", "EBS CSI 드라이버 애드온을 설치한 뒤 다시 실행하세요.")
        if drivers is None:
            return
        installed = [(item.get("metadata") or {}).get("name") for item in drivers.get("items", [])]
        if provisioner.endswith("csi.aws.com") or provisioner.endswith("csi.k8s.io"):
            if provisioner not in installed:
                self.report.add(
                    "CSI 드라이버 설치", FAIL,
                    "StorageClass 의 provisioner " + provisioner + " 에 해당하는 CSIDriver 가 없습니다(설치된 것: " + (", ".join(filter(None, installed)) or "없음") + ")",
                    "PVC 가 Pending 으로 남아 배포가 '성공한 것처럼' 보이는 상태를 막기 위해 중단했습니다.\n"
                    "EKS 애드온 " + ("aws-ebs-csi-driver" if provisioner == EBS_CSI else provisioner) + " 를 설치하고 다시 실행하세요.",
                )
            else:
                self.report.add("CSI 드라이버 설치", PASS, provisioner)
        else:
            self.report.add("CSI 드라이버 설치", WARN, "in-tree/비표준 provisioner(" + provisioner + ") — 자동 확인 범위 밖입니다. 실제 PVC 바인딩을 status 로 확인하세요.")

    # ── AMP / RDS (기존 리소스 확인) ────────────────────────────────
    def amp(self):
        if self.config.metrics_backend != "managed":
            # eks 선택: AMP 를 쓰지 않으므로 워크스페이스 조회를 시도하지 않는다
            # (없는 권한·없는 자원을 사전점검 항목으로 만들지 않는다). 대신 diagnosis_metrics() 가 본다.
            return
        document = self._json(
            ["aws", "amp", "describe-workspace", "--workspace-id", self.config["amp_workspace_id"], "--region", self.config["region"], "--output", "json"],
            "AMP 워크스페이스", "amp_workspace_id/region 을 확인하세요. 이 도구는 워크스페이스를 만들지 않습니다.",
        )
        if not document:
            return
        workspace = document.get("workspace", {})
        if workspace.get("arn") != self.config.amp_workspace_arn:
            self.report.add("AMP ARN 일치", FAIL, "실제 " + str(workspace.get("arn")) + " ≠ 기대 " + self.config.amp_workspace_arn, "계정/리전/워크스페이스 ID 를 일치시키세요.")
        elif workspace.get("status", {}).get("statusCode") != "ACTIVE":
            self.report.add("AMP 상태", FAIL, "statusCode=" + str(workspace.get("status", {}).get("statusCode")), "ACTIVE 상태의 워크스페이스를 지정하세요.")
        else:
            self.report.add("AMP ARN 일치", PASS, workspace.get("arn"))

    def diagnosis_metrics(self):
        """진단이 클러스터 안 Prometheus 를 고른 경우에만 질의 대상 Service 를 확인한다.

        managed(AMP) 선택이면 아무것도 하지 않는다 — amp() 가 이미 확인한다.
        Service 이름/포트가 실제와 다르면 콘솔은 기동하지만 진단이 전부 '증거 없음' 이
        되므로, 그 상태를 '정상 배포' 로 넘기지 않기 위해 여기서 본다.
        """
        prometheus = self.config.prometheus
        if prometheus is None:
            return
        name = "진단 Prometheus Service"
        document = self._json(
            ["kubectl", "get", "service", prometheus["service"],
             "--namespace", prometheus["namespace"], "--output", "json"],
            name,
            "설정 최상위 prometheus_namespace/prometheus_service 를 실제 Service 와 일치시키세요"
            "(이 도구는 Prometheus 를 설치하지 않습니다).",
        )
        if not document:
            return
        ports = [entry.get("port") for entry in ((document.get("spec") or {}).get("ports") or [])]
        target = prometheus["port"]
        where = prometheus["service"] + "." + prometheus["namespace"] + ":" + str(target)
        if target in ports:
            self.report.add(name, PASS, where)
        else:
            self.report.add(
                name, FAIL, where + " — 실제 포트 " + str(ports),
                "설정 최상위 prometheus_port 를 실제 Service 포트로 맞추세요"
                "(차트 기본 80, 샤딩 구성은 9090).",
            )

    def rds(self):
        identifiers = self.config["verify_rds_identifiers"]
        if not identifiers:
            self.report.add("RDS 대상 확인", SKIP, "verify_rds_identifiers 가 비어 있음(확인 생략)")
            return
        for identifier in identifiers:
            document = self._json(
                ["aws", "rds", "describe-db-instances", "--db-instance-identifier", identifier, "--region", self.config["region"], "--output", "json"],
                "RDS 존재(" + identifier + ")", "식별자/리전을 확인하세요. 이 도구는 DB 를 만들거나 변경하지 않습니다.",
            )
            if document:
                instances = document.get("DBInstances") or []
                state = instances[0].get("DBInstanceStatus") if instances else "없음"
                self.report.add("RDS 존재(" + identifier + ")", PASS, "status=" + str(state) + " (읽기 확인만)")

    # ── IRSA (OIDC 신뢰관계 + 소유 태그) ────────────────────────────
    def _csi_driver_present(self, provisioner):
        drivers = self._json(["kubectl", "get", "csidrivers", "--output", "json"], "CSI 드라이버 설치", "EBS CSI 드라이버 애드온을 설치한 뒤 다시 실행하세요.")
        if drivers is None:
            return False
        installed = [(item.get("metadata") or {}).get("name") for item in drivers.get("items", [])]
        if provisioner in installed:
            self.report.add("CSI 드라이버 설치", PASS, provisioner)
            return True
        self.report.add(
            "CSI 드라이버 설치", FAIL,
            "생성할 StorageClass 의 provisioner " + provisioner + " 에 해당하는 CSIDriver 가 없습니다(설치된 것: "
            + (", ".join(filter(None, installed)) or "없음") + ")",
            "PVC 가 Pending 으로 남아 배포가 '성공한 것처럼' 보이는 상태를 막기 위해 중단했습니다.\n"
            "EKS 애드온 aws-ebs-csi-driver 를 설치하고 다시 실행하세요.",
        )
        return False

    def irsa(self, cluster):
        role_name = self.config["role_arn"].split("/")[-1]
        document = self._json(
            ["aws", "iam", "get-role", "--role-name", role_name, "--output", "json"],
            "IAM 역할 존재", "role_arn 의 역할을 먼저 만들고 관리자가 검증한 최소권한 정책을 붙이세요(이 도구는 IAM 을 만들지 않습니다).",
            absent_ok=("--create-iam 으로 apply 에서 생성·최소권한 정책 부착 예정(" + role_name + ")"
                       if self.create_iam else None),
        )
        if not document:
            return
        role = document.get("Role", {})
        trust = role.get("AssumeRolePolicyDocument")
        trust_text = json.dumps(trust, ensure_ascii=False) if not isinstance(trust, str) else trust
        issuer = ((cluster or {}).get("identity") or {}).get("oidc", {}).get("issuer", "")
        provider_host = issuer.replace("https://", "")
        subject = "system:serviceaccount:" + self.config["namespace"] + ":" + self.config["service_account"]
        problems = []
        if provider_host and provider_host not in trust_text:
            problems.append("신뢰정책에 클러스터 OIDC 공급자(" + provider_host + ")가 없습니다")
        if subject not in trust_text:
            problems.append("신뢰정책 조건에 " + subject + " 가 없습니다")
        if problems:
            self.report.add(
                "IRSA 신뢰관계", FAIL, "; ".join(problems),
                "역할 신뢰정책의 조건을 이 네임스페이스/서비스어카운트 sub 로 한정해 수정하세요(와일드카드로 넓히지 말 것).",
            )
        else:
            self.report.add("IRSA 신뢰관계", PASS, subject + " ← " + (provider_host or "(OIDC 미확인)"))
        tags = {item.get("Key"): item.get("Value") for item in role.get("Tags") or []}
        expected = self.config.ownership_tags
        conflict = {key: tags[key] for key in expected if key in tags and tags[key] != expected[key]}
        if conflict:
            self.report.add(
                "IAM 역할 소유 태그", FAIL, "다른 환경 소유로 태깅된 역할입니다: " + json.dumps(conflict, ensure_ascii=False),
                "다른 환경(" + ", ".join(conflict.values()) + ")의 역할을 재사용하지 않습니다. 이 배포용 역할을 따로 만들거나 태그를 정정하세요.",
            )
        elif not any(key in tags for key in expected):
            self.report.add("IAM 역할 소유 태그", WARN, "소유 태그가 없습니다. 역할에 " + json.dumps(expected, ensure_ascii=False) + " 태그를 붙이는 것을 권장합니다(이 도구는 IAM 을 바꾸지 않습니다).")
        else:
            self.report.add("IAM 역할 소유 태그", PASS, json.dumps({key: tags[key] for key in expected if key in tags}, ensure_ascii=False))
        if not self.create_iam:
            # 기존 역할의 정책은 읽지 않는다(추가 IAM 읽기 권한을 요구하지 않기 위해).
            # '모델 확인 PASS' 를 '호출 성공 보장' 으로 읽지 않도록 한계를 명시한다.
            self.report.add(
                "기존 역할 권한", WARN,
                "기존 역할에 붙어 있는 정책의 내용은 확인하지 않았습니다(사전점검은 모델 확인까지만 합니다).",
                "--create-iam 없이 배포하면 Bedrock/"
                + ("AMP" if self.config.metrics_backend == "managed" else "클러스터 내 Prometheus")
                + " 호출 성공은 보장되지 않습니다. "
                "관리자가 검증한 최소권한 정책이 이미 붙어 있는지 직접 확인하세요.",
            )

    # ── 기존 리소스 소유권(덮어쓰기 방지) ───────────────────────────
    def ownership(self):
        namespace = self.config["namespace"]
        expected = self.config.ownership_tags
        for template in MANAGED_KINDS:
            reference = template.format(sa=self.config["service_account"])
            document = None
            try:
                result = self.runner.run(["kubectl", "get", reference, "--namespace", namespace, "--output", "json"], check=False)
            except OfflineRefused:
                self.report.add("기존 리소스 소유권", SKIP, "오프라인 검증 모드 — 클러스터 확인 안 함")
                return
            if result.code != 0:
                if "NotFound" in result.err or "not found" in result.err.lower():
                    self.existing[reference] = False
                    continue
                self.report.add("기존 리소스 소유권(" + reference + ")", FAIL, (result.err.strip() or "조회 실패")[:300], "kubectl 권한과 네임스페이스를 확인하세요.")
                continue
            try:
                document = json.loads(result.out)
            except ValueError:
                self.report.add("기존 리소스 소유권(" + reference + ")", FAIL, "kubectl 출력을 해석할 수 없습니다.", "kubectl 버전을 확인하세요.")
                continue
            self.existing[reference] = True
            labels = (document.get("metadata") or {}).get("labels") or {}
            mismatch = {key: labels.get(key) for key in expected if labels.get(key) != expected[key]}
            if mismatch:
                self.report.add(
                    "기존 리소스 소유권(" + reference + ")", FAIL,
                    "이미 존재하지만 우리 소유 레이블이 아닙니다: " + json.dumps(mismatch, ensure_ascii=False),
                    "같은 이름의 기존 리소스를 덮어쓰지 않습니다. 이름을 바꾸거나(설정의 service_account 등) 해당 리소스 소유자와 확인하세요.",
                )
            else:
                self.report.add("기존 리소스 소유권(" + reference + ")", PASS, "우리 소유 — 갱신 대상")
        present = [name for name, exists in self.existing.items() if exists]
        self.report.add("재실행 판정", PASS, ("기존 리소스 재사용: " + ", ".join(present)) if present else "신규 설치(기존 리소스 없음)")

    # ── Bedrock 모델(읽기 전용, 호출 없음) ─────────────────────────
    def model(self):
        if not self.config.manual_ai_enabled:
            self.report.add(
                "수동 AI 모델", FAIL,
                "manual_ai.enabled=false — 수동 AI 진단 없이 배포합니다(이유: " + str(self.config["manual_ai"].get("disabled_reason")) + ")",
                "모델을 정하지 않은 상태를 '완료' 로 보고하지 않습니다. 의도한 비활성이면 --allow-no-model 을 함께 지정하세요.",
            ) if not self.config.get("allow_no_model") else self.report.add(
                "수동 AI 모델", WARN, "의도적 비활성(--allow-no-model). 이 배포는 'UI 만 구성' 이며 수동 AI 진단은 미구성입니다.",
            )
            return
        # 추론 프로파일은 형식만 보지 않는다 — GetInferenceProfile 로 목적지 모델을 확인하고,
        # 확인된 ARN 목록을 돌려준다(그 값으로만 IAM 정책을 만든다). 지연 import 는 순환 참조 회피.
        from . import bedrock_preflight

        self.verified_model_arns = bedrock_preflight.verify(self)
        return self.verified_model_arns

    def run_all(self, need_docker=False):
        """테스트/단독 실행용 전체 점검(실제 흐름은 deploy.run 이 단계별로 호출)."""
        self.tools(need_docker=need_docker)
        self.identity()
        cluster = self.cluster()
        self.kube_context(cluster)
        self.namespace()
        self.storage()
        self.amp()
        self.diagnosis_metrics()
        self.rds()
        self.irsa(cluster)
        self.ownership()
        self.model()
        return self.report
