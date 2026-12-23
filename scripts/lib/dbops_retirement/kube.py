"""kubectl 어댑터 — 읽기/CAS 주석/서버강제 삭제만 노출한다. 임의 verb/path 메서드는 없다.

왜 kubectl 인가: discovery CronJob 이미지에 kubectl 과 aws CLI 는 이미 있고 boto3/kubernetes
클라이언트는 없다. 새 런타임 의존성을 만들지 않는다.

삭제는 **서버가 강제하는 선행조건**으로만 한다:
  ``kubectl delete --raw <API path> -f -`` + stdin 의 ``DeleteOptions.preconditions{uid,
  resourceVersion}``. 읽고 나서 이름으로 지우는 경로(TOCTOU)는 이 파일에 존재하지 않는다.
  (kubectl v0.32.0 pkg/cmd/delete/delete.go: ``--raw`` 는 로컬 파일/stdin 정확히 1개와 함께
  유효하고 RawDelete 가 그 본문을 그대로 보낸다. ``--raw`` 와 ``-o`` 는 상호배타다.)

오류 분류 원칙: rc!=0 은 **절대** '없음' 으로 해석하지 않는다. 부재는 (a) ``--ignore-not-found``
의 rc=0 + 빈 출력, 또는 (b) 응답 본문이 구조화된 ``Status{reason:NotFound}`` 인 경우만이다.
"""
from __future__ import annotations

import json
import subprocess
import time

from . import identity as ident
from .errors import ApiError, PreconditionFailed

API_PATHS = {
    "deployments": "/apis/apps/v1/namespaces/{ns}/deployments/{name}",
    "services": "/api/v1/namespaces/{ns}/services/{name}",
    "configmaps": "/api/v1/namespaces/{ns}/configmaps/{name}",
    "secrets": "/api/v1/namespaces/{ns}/secrets/{name}",
    "poddisruptionbudgets": "/apis/policy/v1/namespaces/{ns}/poddisruptionbudgets/{name}",
}


def default_runner(argv: list, *, stdin: str | None = None, timeout: int = 60):
    """(rc, stdout, stderr). 실행 자체가 불가한 경우는 ApiError 로 올린다(부재와 섞지 않는다)."""
    run_args = [argv]  # the single positional argument: the caller's exec-form argv list (shell=False)
    try:
        completed = subprocess.run(*run_args, input=stdin, capture_output=True, text=True,
                                   timeout=timeout, check=False)
    except FileNotFoundError:
        raise ApiError("api_error", f"{argv[0]} is not on PATH") from None
    except subprocess.TimeoutExpired:
        raise ApiError("api_error", f"{' '.join(argv[:3])} timed out") from None
    return completed.returncode, completed.stdout, completed.stderr


def _api_path(kind: str, namespace: str, name: str) -> str:
    """경로를 조립하기 전에 **양쪽 세그먼트를 검증**한다.

    호출자가 버그여도 ``../`` 나 ``?`` 같은 세그먼트로 allowlist 밖의 리소스를 가리킬 수 없게
    한다(경로 조립은 이 함수 하나로만 한다).
    """
    if kind not in API_PATHS:
        raise ApiError("api_error", f"kind {kind!r} is not in the allowlist")
    if not ident.DNS1123_LABEL.fullmatch(namespace or ""):
        raise ApiError("api_error", "namespace must be a DNS-1123 label")
    if namespace in ident.DENIED_NAMESPACES:
        raise ApiError("api_error", f"namespace {namespace!r} is denied for destructive calls")
    if not ident.DNS1123_SUBDOMAIN.fullmatch(name or ""):
        raise ApiError("api_error", "resource name must be a DNS-1123 subdomain")
    return API_PATHS[kind].format(ns=namespace, name=name)


def _status_reason(blob: str) -> str:
    """응답 본문에서 **구조화된** Status.reason 만 뽑는다. 느슨한 문자열 매칭은 하지 않는다."""
    text = (blob or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return ""
    try:
        body = json.loads(text[start:end + 1])
    except ValueError:
        return ""
    if not isinstance(body, dict) or body.get("kind") != "Status":
        return ""
    return str(body.get("reason") or "")


WORKLOAD_KINDS = ("deployments", "statefulsets", "daemonsets", "replicasets", "jobs",
                  "cronjobs", "pods")


def normalize_workload(kind: str, obj: dict) -> dict:
    """어떤 워크로드든 ``spec.template.spec`` 에 pod 스펙이 오도록 모양을 맞춘다."""
    meta = dict(obj.get("metadata") or {})
    spec = obj.get("spec") or {}
    if kind == "pods":
        template = {"metadata": {"labels": dict(meta.get("labels") or {})}, "spec": spec}
    elif kind == "cronjobs":
        template = (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {})
    else:
        template = spec.get("template") or {}
    meta["dbops_workload_kind"] = kind
    return {"metadata": meta, "spec": {"template": template}}


class KubectlClient:
    def __init__(self, *, runner=None, kubectl: str = "kubectl", timeout: int = 60,
                 delete_retries: int = 3, retry_sleep=time.sleep, retry_backoff: float = 2.0):
        self._runner = runner or default_runner
        self._kubectl = kubectl
        self._timeout = timeout
        self.delete_retries = max(1, int(delete_retries))
        self._sleep = retry_sleep
        self._backoff = retry_backoff
        self.calls = 0

    # ------------------------------------------------------------------ 전송
    def _run(self, args: list, *, stdin: str | None = None):
        self.calls += 1
        return self._runner([self._kubectl] + args, stdin=stdin, timeout=self._timeout)

    def _get_json(self, args: list):
        """rc!=0 은 전부 ApiError. 부재는 rc=0 + 빈 출력으로만 표현된다."""
        rc, out, err = self._run(args + ["-o", "json"])
        if rc != 0:
            reason = _status_reason(out) or _status_reason(err)
            raise ApiError("api_error", f"kubectl rc={rc} reason={reason or 'unclassified'}: "
                                        f"{(err or out).strip()[:200]}")
        if not out.strip():
            return None
        try:
            parsed = json.loads(out)
        except ValueError:
            raise ApiError("api_error", "kubectl returned a non-JSON body") from None
        if not isinstance(parsed, dict):
            raise ApiError("api_error", "kubectl returned an unexpected JSON shape")
        return parsed

    # ------------------------------------------------------------------ 읽기
    def get(self, kind: str, name: str, namespace: str) -> dict | None:
        """None = **깨끗한 부재**(rc=0, 빈 출력). 그 밖의 모든 실패는 ApiError 다."""
        if kind not in API_PATHS:
            raise ApiError("api_error", f"kind {kind!r} is not in the allowlist")
        return self._get_json(["get", ident.KIND_SINGULAR[kind], name, "-n", namespace,
                               "--ignore-not-found"])

    def list_deployments(self, namespace: str, selector: str | None = None) -> list:
        args = ["get", "deployments", "-n", namespace]
        if selector:
            args += ["-l", selector]
        return self._list(args, "deployment")

    def list_services(self, namespace: str) -> list:
        return self._list(["get", "services", "-n", namespace], "service")

    def list_pod_disruption_budgets(self, namespace: str) -> list:
        return self._list(["get", "poddisruptionbudgets", "-n", namespace], "pdb")

    def list_workloads(self, namespace: str) -> dict:
        """pod 스펙을 가진 **모든** 워크로드. 공유 판정의 입력이다.

        Deployment 만 보면 StatefulSet/DaemonSet/Job/CronJob/독립 Pod 가 쓰는 공용 Secret 을
        '전용' 으로 오판한다. 하나라도 읽지 못하면 ``complete`` 가 False 가 되고, 호출자는
        배타성을 증명할 수 없으므로 후보를 **보존**한다.
        """
        collected = []
        errors = []
        complete = True
        for kind in WORKLOAD_KINDS:
            try:
                items = self._list(["get", kind, "-n", namespace], kind)
            except ApiError as error:
                complete = False
                errors.append(kind + ": " + str(error.detail or error.code))
                continue
            for item in items:
                collected.append(normalize_workload(kind, item))
        return {"items": collected, "complete": complete, "errors": errors}

    def list_pods(self, namespace: str, selector: str) -> list:
        """Foreground 삭제 후 **Pod 가 전부 사라졌는지** 확인하는 용도.

        WS/PROD 템플릿은 Pod 에 ``prometheus.io/scrape`` 주석을 달고 있어, Service 삭제만으로는
        수집이 멈추지 않는다. 따라서 '수집 제거' 주장은 Pod 부재까지 확인한 뒤에만 한다.
        """
        if not selector:
            raise ApiError("api_error", "a label selector is required to list pods")
        return self._list(["get", "pods", "-n", namespace, "-l", selector], "pod")

    def list_markers(self, namespace: str) -> list:
        selector = f"{ident.LABEL_MANAGED_BY}={ident.MANAGED_BY_MARKER}"
        return self._list(["get", "configmaps", "-n", namespace, "-l", selector], "marker")

    def _list(self, args: list, what: str) -> list:
        body = self._get_json(args)
        if body is None:
            raise ApiError("api_error", f"{what} listing returned an empty body")
        items = body.get("items")
        if not isinstance(items, list):
            raise ApiError("api_error", f"{what} listing has no items array")
        if (body.get("metadata") or {}).get("continue"):
            # 잘린 목록으로 '대상 없음' 을 판단하지 않는다.
            raise ApiError("api_error", f"{what} listing was truncated")
        return items

    # ------------------------------------------------------------------ marker 쓰기
    def create_configmap(self, manifest: dict) -> dict:
        rc, out, err = self._run(["create", "-f", "-", "-o", "json"],
                                 stdin=json.dumps(manifest))
        if rc != 0:
            reason = _status_reason(out) or _status_reason(err)
            if reason == "AlreadyExists":
                raise PreconditionFailed("precondition_failed",
                                         "the marker already exists; re-read it instead")
            raise ApiError("api_error", f"ConfigMap create rc={rc} reason={reason or 'unclassified'}")
        try:
            return json.loads(out) if out.strip() else {}
        except ValueError:
            raise ApiError("api_error", "create returned a non-JSON body") from None

    def patch_configmap_cas(self, namespace: str, name: str, *, resource_version: str, uid: str,
                            values: dict, labels: dict | None = None) -> dict:
        """data/라벨만 교체. test 연산이 CAS 를 보장한다(metadata/binaryData 경로는 등장하지 않는다)."""
        patch = [{"op": "test", "path": "/metadata/resourceVersion", "value": resource_version},
                 {"op": "test", "path": "/metadata/uid", "value": uid}]
        for key in sorted(values):
            patch.append({"op": "add", "path": "/data/" + _pointer(key), "value": values[key]})
        for key in sorted(labels or {}):
            patch.append({"op": "add", "path": "/metadata/labels/" + _pointer(key),
                          "value": (labels or {})[key]})
        rc, out, err = self._run(["patch", "configmap", name, "-n", namespace, "--type", "json",
                                  "-p", json.dumps(patch), "-o", "json"])
        if rc != 0:
            reason = _status_reason(out) or _status_reason(err)
            if reason in ("Conflict", "Invalid", "UnprocessableEntity"):
                raise PreconditionFailed("precondition_failed",
                                         f"marker CAS failed ({reason}); it changed since we read it")
            raise ApiError("api_error", f"marker patch rc={rc} reason={reason or 'unclassified'}")
        try:
            return json.loads(out) if out.strip() else {}
        except ValueError:
            raise ApiError("api_error", "patch returned a non-JSON body") from None

    # ------------------------------------------------------------------ 대상 리소스 쓰기
    def annotate_cas(self, kind: str, name: str, namespace: str, *, resource_version: str,
                     annotations: dict) -> dict:
        """``--resource-version`` = 서버측 CAS. pod template 이 아니라 metadata 만 건드리므로
        롤아웃을 유발하지 않는다. 삭제의 안전 근거는 아니며(그건 DeleteOptions 가 한다),
        '우리가 읽은 세대' 를 기록·고정하는 용도다."""
        if kind not in API_PATHS:
            raise ApiError("api_error", f"kind {kind!r} is not in the allowlist")
        args = ["annotate", ident.KIND_SINGULAR[kind], name, "-n", namespace, "--overwrite",
                "--resource-version=" + str(resource_version)]
        for key in sorted(annotations):
            # kubectl 의 삭제 문법은 'key-' 이고 'key-=' 가 아니다. 호출자는 삭제할 키에
            # 접미사 '-' 를 붙여 빈 값을 넘기므로, 여기서 '=' 를 붙이지 않는다.
            if key.endswith("-") and str(annotations[key]) == "":
                args.append(key)
            else:
                args.append(f"{key}={annotations[key]}")
        rc, out, err = self._run(args + ["-o", "json"])
        if rc != 0:
            reason = _status_reason(out) or _status_reason(err)
            if reason in ("Conflict", "NotFound"):
                raise PreconditionFailed("precondition_failed",
                                         f"annotate CAS failed ({reason})")
            raise ApiError("api_error", f"annotate rc={rc} reason={reason or 'unclassified'}")
        try:
            return json.loads(out) if out.strip() else {}
        except ValueError:
            raise ApiError("api_error", "annotate returned a non-JSON body") from None

    def delete_precondition(self, kind: str, name: str, namespace: str, *, uid: str,
                            resource_version: str | None = None,
                            propagation: str = "Foreground") -> str:
        """서버강제 선행조건 삭제. 반환 ``deleted`` | ``absent``.

        UID(+선택적 resourceVersion)가 맞지 않으면 **apiserver 가** 409 Conflict 로 거부한다.
        따라서 재생성된 동명 리소스를 지우는 경로가 없다.
        """
        if not ident.UID_RE.fullmatch(uid or ""):
            raise ApiError("api_error", f"a Kubernetes UID is required to delete {kind}/{name}")
        path = _api_path(kind, namespace, name)
        preconditions = {"uid": uid}
        if resource_version:
            preconditions["resourceVersion"] = str(resource_version)
        body = json.dumps({"apiVersion": "v1", "kind": "DeleteOptions",
                           "preconditions": preconditions,
                           "propagationPolicy": propagation})
        last = ""
        delay = 1.0
        for attempt in range(self.delete_retries):
            # --raw 와 -o 는 상호배타이므로 출력 포맷 옵션을 붙이지 않는다.
            rc, out, err = self._run(["delete", "--raw", path, "-f", "-"], stdin=body)
            if rc == 0:
                return "deleted"
            reason = _status_reason(out) or _status_reason(err)
            if reason == "NotFound":
                return "absent"
            if reason in ("Conflict", "BadRequest", "Invalid"):
                raise PreconditionFailed(
                    "uid_mismatch" if reason == "Conflict" else "precondition_failed",
                    f"{kind}/{name} delete refused by the apiserver ({reason}); the object was "
                    f"replaced or the preconditions no longer hold")
            if reason in ("Forbidden", "Unauthorized"):
                raise ApiError("api_error", f"{kind}/{name} delete forbidden ({reason})")
            last = (err or out).strip()[:200]
            if attempt + 1 < self.delete_retries:
                self._sleep(delay)
                delay *= self._backoff
        raise ApiError("delete_failed", f"{kind}/{name} delete failed after "
                                        f"{self.delete_retries} attempts: {last}")

    def confirm_absent(self, kind: str, name: str, namespace: str, *, uid: str) -> dict:
        """삭제 후 상태 확인.

        반환 ``{"absent": bool, "replacement_present": bool, "live_uid": str}``.
        같은 이름이 **다른 UID** 로 다시 존재하면 우리가 지운 객체는 사라졌지만 정리가 끝난 것은
        아니다. 이 경우 ``absent`` 는 True 라도 ``replacement_present`` 가 True 이고, 호출자는
        '수집이 제거됐다' 고 주장하지 않고 marker 를 retiring 으로 남겨 운영자 검토를 받는다.
        Deployment 가 다시 생겼다는 사실은 **은퇴 완료의 근거가 아니다**.
        """
        live = self.get(kind, name, namespace)
        if live is None:
            return {"absent": True, "replacement_present": False, "live_uid": ""}
        live_uid = ((live.get("metadata") or {}).get("uid")) or ""
        if live_uid == uid:
            return {"absent": False, "replacement_present": False, "live_uid": live_uid}
        return {"absent": True, "replacement_present": True, "live_uid": live_uid}


def _pointer(segment: str) -> str:
    """RFC6901 이스케이프 — 키에 '~' 나 '/' 가 있어도 다른 경로를 가리키지 못한다."""
    return segment.replace("~", "~0").replace("/", "~1")
