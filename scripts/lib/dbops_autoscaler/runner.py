"""aws CLI / kubectl 어댑터. 허용된 호출만 메서드로 노출하고 임의 verb 는 없다.

- shell 을 쓰지 않는다. 모든 호출은 argv 리스트이고 문자열 보간이 셸에 닿는 경로가 없다.
- rc != 0 을 **절대** '없음' 으로 해석하지 않는다. 부재는 (a) ``--ignore-not-found`` 의
  rc=0 + 빈 출력, 또는 (b) AWS 가 자원별 NotFound 계열 오류코드를 돌려준 경우만이다.
- boto3/kubernetes 파이썬 클라이언트를 쓰지 않는다(배포 이미지에 없다).
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess

from . import identity as ident
from .errors import ApiError

DEFAULT_TIMEOUT = 60

_ERROR_CODE_RE = re.compile(
    r"An error occurred \((?P<code>[A-Za-z0-9_.]+)\) when calling the "
    r"(?P<operation>[A-Za-z0-9]+) operation", re.MULTILINE)

IAM_ABSENT_CODES = ("NoSuchEntity",)
EKS_ABSENT_CODES = ("ResourceNotFoundException",)
ASG_VALIDATION_CODES = ("ValidationError",)


def default_runner(argv, *, stdin=None, timeout=DEFAULT_TIMEOUT):
    """(rc, stdout, stderr). 실행 불가/타임아웃은 ApiError — 성공·부재와 섞지 않는다."""
    run_args = [list(argv)]  # the single positional argument: the exec-form argv list (shell=False)
    try:
        completed = subprocess.run(*run_args, input=stdin, capture_output=True,
                                   text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        raise ApiError("{0} is not on PATH".format(argv[0])) from None
    except subprocess.TimeoutExpired:
        raise ApiError("{0} timed out after {1}s".format(" ".join(list(argv)[:3]), timeout)) from None
    return completed.returncode, completed.stdout, completed.stderr


def _fingerprint(value: str) -> str:
    """자격증명 원문 대신 비교용 지문. 빈 값은 빈 지문(거짓 일치를 만들지 않는다)."""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def error_code(stderr: str) -> str:
    match = _ERROR_CODE_RE.search(stderr or "")
    return match.group("code") if match else ""


class AwsClient:
    """읽기는 자유, 쓰기는 이 클래스가 가진 **정확히 네 가지** 변경 메서드뿐이다."""

    def __init__(self, *, region: str, runner=None, aws: str = "aws",
                 timeout: int = DEFAULT_TIMEOUT):
        if not ident.REGION_RE.fullmatch(region or ""):
            raise ApiError("AwsClient requires a valid region")
        self._runner = runner or default_runner
        self._aws = aws
        self._region = region
        self._timeout = timeout
        self.calls = []
        self.mutations = []
        self._identity = None

    def _run(self, args, *, stdin=None):
        argv = [self._aws] + list(args) + ["--region", self._region,
                                           "--output", "json", "--no-cli-pager"]
        self.calls.append(argv)
        return self._runner(argv, stdin=stdin, timeout=self._timeout)

    def _json(self, args, *, absent_codes=(), stdin=None):
        """성공 → dict. absent_codes 에 해당하는 오류 → None. 그 외 실패 → ApiError."""
        rc, out, err = self._run(args, stdin=stdin)
        if rc != 0:
            code = error_code(err)
            if code and code in absent_codes:
                return None
            raise ApiError("aws {0} failed rc={1} code={2}: {3}".format(
                " ".join(list(args)[:2]), rc, code or "unclassified",
                (err or out).strip()[:200]), aws_error_code=code)
        text = (out or "").strip()
        if not text:
            return {}
        try:
            body = json.loads(text)
        except ValueError:
            raise ApiError("aws {0} returned a non-JSON body".format(" ".join(list(args)[:2])),
                           code="parse_error") from None
        if not isinstance(body, dict):
            raise ApiError("aws {0} returned an unexpected JSON shape".format(
                " ".join(list(args)[:2])), code="parse_error")
        return body

    def runner_for_diagnostics(self):
        """diagnostics 모듈에 넘기는 읽기 전용 러너. region/출력형식 바인딩을 그대로 쓴다."""
        def run(argv, *, stdin=None, timeout=None):
            return self._run(list(argv), stdin=stdin)
        return run

    # -------------------------------------------------------------------- 읽기
    def caller_identity(self) -> dict:
        if self._identity is not None:
            return self._identity
        body = self._json(["sts", "get-caller-identity"])
        account = str((body or {}).get("Account") or "")
        if not ident.ACCOUNT_ID_RE.fullmatch(account):
            raise ApiError("sts returned no usable Account", code="identity_unresolved")
        self._identity = {"account_id": account, "arn": str((body or {}).get("Arn") or "")}
        return self._identity

    def describe_cluster(self, cluster_name: str) -> dict:
        body = self._json(["eks", "describe-cluster", "--name", cluster_name],
                          absent_codes=EKS_ABSENT_CODES)
        if body is None:
            raise ApiError("EKS cluster {0!r} does not exist in {1}".format(
                cluster_name, self._region), code="precondition_failed")
        cluster = body.get("cluster")
        if not isinstance(cluster, dict):
            raise ApiError("describe-cluster returned no cluster object", code="parse_error")
        return cluster

    def describe_nodegroup(self, cluster_name: str, nodegroup_name: str) -> dict:
        body = self._json(["eks", "describe-nodegroup", "--cluster-name", cluster_name,
                           "--nodegroup-name", nodegroup_name],
                          absent_codes=EKS_ABSENT_CODES)
        if body is None:
            raise ApiError("managed nodegroup {0!r} does not exist on cluster {1!r}".format(
                nodegroup_name, cluster_name), code="precondition_failed")
        nodegroup = body.get("nodegroup")
        if not isinstance(nodegroup, dict):
            raise ApiError("describe-nodegroup returned no nodegroup object", code="parse_error")
        return nodegroup

    def describe_asg(self, asg_name: str) -> dict:
        if not ident.ASG_NAME_RE.fullmatch(asg_name or ""):
            raise ApiError("refusing to describe a malformed ASG name")
        body = self._json(["autoscaling", "describe-auto-scaling-groups",
                           "--auto-scaling-group-names", asg_name])
        groups = (body or {}).get("AutoScalingGroups")
        if not isinstance(groups, list):
            raise ApiError("describe-auto-scaling-groups returned no list", code="parse_error")
        exact = [g for g in groups if isinstance(g, dict)
                 and g.get("AutoScalingGroupName") == asg_name]
        if len(exact) != 1:
            raise ApiError("expected exactly 1 ASG named {0!r}, saw {1}".format(
                asg_name, len(exact)), code="precondition_failed")
        return exact[0]

    def describe_scheduled_actions(self, asg_name: str) -> list:
        body = self._json(["autoscaling", "describe-scheduled-actions",
                           "--auto-scaling-group-name", asg_name])
        actions = (body or {}).get("ScheduledUpdateGroupActions")
        if not isinstance(actions, list):
            raise ApiError("describe-scheduled-actions returned no list", code="parse_error")
        return actions

    def describe_policies(self, asg_name: str) -> list:
        body = self._json(["autoscaling", "describe-policies",
                           "--auto-scaling-group-name", asg_name])
        policies = (body or {}).get("ScalingPolicies")
        if not isinstance(policies, list):
            raise ApiError("describe-policies returned no list", code="parse_error")
        return policies

    def list_oidc_providers(self) -> list:
        body = self._json(["iam", "list-open-id-connect-providers"])
        providers = (body or {}).get("OpenIDConnectProviderList")
        if not isinstance(providers, list):
            raise ApiError("list-open-id-connect-providers returned no list", code="parse_error")
        return [str(p.get("Arn") or "") for p in providers if isinstance(p, dict)]

    def get_role(self, role_name: str):
        """역할 dict 또는 None(존재하지 않음). 권한 오류는 None 이 아니라 ApiError 다."""
        body = self._json(["iam", "get-role", "--role-name", role_name],
                          absent_codes=IAM_ABSENT_CODES)
        if body is None:
            return None
        role = body.get("Role")
        if not isinstance(role, dict):
            raise ApiError("get-role returned no Role object", code="parse_error")
        return role

    def get_role_policy(self, role_name: str, policy_name: str):
        body = self._json(["iam", "get-role-policy", "--role-name", role_name,
                           "--policy-name", policy_name], absent_codes=IAM_ABSENT_CODES)
        if body is None:
            return None
        return body

    def list_role_policies(self, role_name: str) -> list:
        """인라인 정책 **이름 목록**. 우리 것 외에 뭐가 더 붙어 있는지 보려면 필요하다."""
        body = self._json(["iam", "list-role-policies", "--role-name", role_name],
                          absent_codes=IAM_ABSENT_CODES)
        if body is None:
            return []
        names = (body or {}).get("PolicyNames")
        if not isinstance(names, list):
            raise ApiError("list-role-policies returned no list", code="parse_error")
        return [str(n) for n in names]

    def list_attached_role_policies(self, role_name: str) -> list:
        body = self._json(["iam", "list-attached-role-policies", "--role-name", role_name],
                          absent_codes=IAM_ABSENT_CODES)
        if body is None:
            return []
        attached = (body or {}).get("AttachedPolicies")
        if not isinstance(attached, list):
            raise ApiError("list-attached-role-policies returned no list", code="parse_error")
        return attached

    # -------------------------------------------------------------------- 변경
    def create_role(self, *, role_name: str, assume_role_policy: dict, tags: list,
                    description: str) -> dict:
        args = ["iam", "create-role", "--role-name", role_name,
                "--assume-role-policy-document", json.dumps(assume_role_policy, sort_keys=True),
                "--description", description,
                "--tags", json.dumps(tags, sort_keys=True)]
        self.mutations.append(("create_role", role_name))
        body = self._json(args)
        role = (body or {}).get("Role")
        if not isinstance(role, dict):
            raise ApiError("create-role returned no Role object", code="parse_error")
        return role

    def update_assume_role_policy(self, *, role_name: str, assume_role_policy: dict) -> None:
        self.mutations.append(("update_assume_role_policy", role_name))
        self._json(["iam", "update-assume-role-policy", "--role-name", role_name,
                    "--policy-document", json.dumps(assume_role_policy, sort_keys=True)])

    def put_role_policy(self, *, role_name: str, policy_name: str, policy: dict) -> None:
        self.mutations.append(("put_role_policy", role_name + "/" + policy_name))
        self._json(["iam", "put-role-policy", "--role-name", role_name,
                    "--policy-name", policy_name,
                    "--policy-document", json.dumps(policy, sort_keys=True)])

    def update_nodegroup_scaling(self, *, cluster_name: str, nodegroup_name: str,
                                 min_size: int, max_size: int) -> dict:
        """MNG minSize/maxSize **만** 조정한다.

        desiredSize 를 받는 매개변수가 아예 없다: 읽은 desired 를 다시 쓰는 순간 그 사이에
        CA 가 늘린 용량(3→4)을 되돌릴(4→3) 수 있기 때문이다. 바닥(min)을 올리면 AWS 가
        desired 를 바닥까지 끌어올려 주므로 scale-out 에는 desired 쓰기가 필요 없다.
        """
        scaling = "minSize={0},maxSize={1}".format(min_size, max_size)
        self.mutations.append(("update_nodegroup_scaling", nodegroup_name, scaling))
        return self._json(["eks", "update-nodegroup-config", "--cluster-name", cluster_name,
                           "--nodegroup-name", nodegroup_name, "--scaling-config", scaling])


class KubectlClient:
    """읽기와 ``apply -f -`` 만 노출한다. delete/drain/evict 경로는 이 파일에 없다."""

    def __init__(self, *, runner=None, kubectl: str = "kubectl",
                 timeout: int = DEFAULT_TIMEOUT, context: str = ""):
        self._runner = runner or default_runner
        self._kubectl = kubectl
        self._timeout = timeout
        self._context = context
        self.calls = []
        self.mutations = []

    def _run(self, args, *, stdin=None):
        argv = [self._kubectl]
        if self._context:
            argv += ["--context", self._context]
        argv += list(args)
        self.calls.append(argv)
        return self._runner(argv, stdin=stdin, timeout=self._timeout)

    def runner_for_diagnostics(self):
        """diagnostics 모듈에 넘기는 읽기 전용 러너. 바인딩된 context 를 그대로 쓴다."""
        def run(argv, *, stdin=None, timeout=None):
            return self._run(list(argv), stdin=stdin)
        return run

    def _json(self, args, *, stdin=None):
        rc, out, err = self._run(args, stdin=stdin)
        if rc != 0:
            raise ApiError("kubectl {0} failed rc={1}: {2}".format(
                " ".join(list(args)[:3]), rc, (err or out).strip()[:200]))
        text = (out or "").strip()
        if not text:
            return None
        try:
            body = json.loads(text)
        except ValueError:
            raise ApiError("kubectl {0} returned a non-JSON body".format(
                " ".join(list(args)[:3])), code="parse_error") from None
        return body

    @staticmethod
    def fingerprint(value: str) -> str:
        """비교 전용 지문. 원문 CA/토큰을 반환하거나 출력하지 않는다."""
        return _fingerprint(value)

    def current_context(self) -> dict:
        """현재 context 의 cluster server/CA 를 읽는다. AWS 설명과 대조하는 데 쓴다.

        ``--raw`` 가 필수다: ``kubectl config view`` 는 기본적으로 인증 데이터를
        ``DATA+OMITTED`` 로 가려서, 가려진 값끼리 비교하면 **항상 일치**해 보인다. 원문은
        반환하지 않고 sha256 지문만 올려 보낸다(자격증명을 로그에 흘리지 않는다).
        """
        body = self._json(["config", "view", "--minify", "--raw", "-o", "json"])
        if not isinstance(body, dict):
            raise ApiError("kubectl config view returned no object", code="parse_error")
        clusters = body.get("clusters")
        if not isinstance(clusters, list) or len(clusters) != 1:
            raise ApiError("the current kubeconfig context does not resolve to exactly 1 cluster",
                           code="kube_context_mismatch")
        entry = clusters[0] if isinstance(clusters[0], dict) else {}
        cluster = entry.get("cluster") if isinstance(entry.get("cluster"), dict) else {}
        ca_data = str(cluster.get("certificate-authority-data") or "")
        if ca_data in ("DATA+OMITTED", "REDACTED"):
            # 가려진 값은 '불일치' 가 아니라 '판정 불가' 다 → mismatch(5) 가 아니라 fail closed(6).
            raise ApiError("kubectl redacted the kubeconfig certificate authority; a redacted "
                           "value can never prove the context matches the cluster")
        return {"name": str(entry.get("name") or ""),
                "server": str(cluster.get("server") or ""),
                "certificate_authority_fingerprint": _fingerprint(ca_data),
                "certificate_authority_present": bool(ca_data),
                "insecure_skip_tls_verify": cluster.get("insecure-skip-tls-verify") is True,
                "current_context": str(body.get("current-context") or "")}

    def get(self, kind: str, name: str, namespace: str = ""):
        """객체 dict 또는 None. rc!=0 은 부재가 아니라 ApiError 다."""
        args = ["get", kind, name]
        if namespace:
            args += ["-n", namespace]
        args += ["--ignore-not-found", "-o", "json"]
        return self._json(args)

    def list(self, kind: str, *, namespace: str = "", selector: str = "",
             all_namespaces: bool = False) -> list:
        """items 리스트. 잘린 목록(continue 토큰)은 거부한다 — 불완전한 목록은 증거가 아니다."""
        args = ["get", kind]
        if all_namespaces:
            args += ["--all-namespaces"]
        elif namespace:
            args += ["-n", namespace]
        if selector:
            args += ["-l", selector]
        args += ["--ignore-not-found", "-o", "json"]
        body = self._json(args)
        if body is None:
            return []
        if not isinstance(body, dict):
            raise ApiError("kubectl get {0} returned an unexpected shape".format(kind),
                           code="parse_error")
        if body.get("kind") != "List" and "items" not in body:
            return [body]
        metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        if metadata.get("continue"):
            raise ApiError("kubectl returned a truncated {0} listing".format(kind))
        items = body.get("items")
        if not isinstance(items, list):
            raise ApiError("kubectl get {0} returned no items list".format(kind),
                           code="parse_error")
        return items

    def rollout_status(self, *, namespace: str, name: str, timeout_seconds: int) -> dict:
        """Deployment 가 실제로 올라왔는지 확인한다. 읽기 전용이고, 미완료는 실패가 아니라 미완료다."""
        rc, out, err = self._run(["rollout", "status", "deployment/" + name,
                                  "-n", namespace,
                                  "--timeout={0}s".format(int(timeout_seconds))])
        return {"complete": rc == 0, "returncode": rc,
                "message": ((out or "") + (err or "")).strip()[:300]}

    def create_object(self, obj: dict) -> str:
        """부재였던 객체는 **create** 로 만든다.

        apply 가 아닌 이유: 부재 확인과 쓰기 사이에 남이 같은 이름을 만들면 apply 는 그것을
        조용히 덮어쓴다. create 는 AlreadyExists 로 실패하므로 경쟁을 거부로 바꿔 준다.
        ``--force`` 나 server-side apply takeover 는 쓰지 않는다.
        """
        payload = json.dumps(obj, sort_keys=True)
        kind = str(obj.get("kind") or "")
        self.mutations.append(("create", kind))
        rc, out, err = self._run(["create", "-f", "-"], stdin=payload)
        if rc != 0:
            message = (err or out).strip()
            if "AlreadyExists" in message or "already exists" in message:
                raise ApiError("{0} already exists: another installer created it between the "
                               "preflight read and the write".format(kind),
                               code="live_state_drifted")
            raise ApiError("kubectl create {0} failed rc={1}: {2}".format(kind, rc, message[:300]))
        return out

    def replace_object(self, obj: dict, *, resource_version: str) -> str:
        """우리 소유 객체는 **resourceVersion 을 건 replace** 로만 갱신한다(409 는 거부)."""
        if not resource_version:
            raise ApiError("refusing to replace an object without a resourceVersion precondition",
                           code="precondition_failed")
        body = json.loads(json.dumps(obj))
        metadata = body.setdefault("metadata", {})
        metadata["resourceVersion"] = resource_version
        kind = str(body.get("kind") or "")
        self.mutations.append(("replace", kind))
        rc, out, err = self._run(["replace", "-f", "-"], stdin=json.dumps(body, sort_keys=True))
        if rc != 0:
            message = (err or out).strip()
            if "Conflict" in message or "please apply your changes to the latest version" in message:
                raise ApiError("{0} changed under us (resourceVersion conflict); refusing to "
                               "overwrite".format(kind), code="live_state_drifted")
            raise ApiError("kubectl replace {0} failed rc={1}: {2}".format(kind, rc, message[:300]))
        return out
