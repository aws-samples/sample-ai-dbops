"""명령 오케스트레이션. 용량 정책과 '변경 직전 재확인' 이 여기에 있다.

용량 정책(안전 방향이 한쪽으로만 열려 있다)
- ``desiredSize`` 를 **절대 쓰지 않는다**. plan 이 읽은 desired 와 apply 가 쓰는 순간 사이에
  CA 가 3→4 로 늘렸다면, 읽은 값을 그대로 쓰는 것은 4→3 축소가 된다. minSize/maxSize 만
  조정하고, 설정의 ``desired_nodes`` 는 노드그룹 **최초 생성 시점의 값**으로만 의미를 갖는다.
- minSize 는 올리기만 한다(바닥 상승은 scale-out 이고, AWS 가 desired 를 바닥까지 끌어올린다).
- maxSize 는 **내리지 않는다**. 천장을 내리는 순간 진행 중인 확장과 경쟁하기 때문에,
  현재 desired 보다 높아도 감소 자체를 거부한다(통제된 중단 프로토콜은 이 단계의 범위 밖이다).

쓰기 방식
- 부재였던 객체는 ``create`` (AlreadyExists 는 거부), 우리 소유 객체는 resourceVersion 을 건
  ``replace`` (409 는 거부). 광범위 ``apply`` 로 남의 객체를 덮어쓰는 경로가 없다.
"""
from __future__ import annotations

from . import identity as ident
from . import manifests
from . import preflight
from .errors import EXIT_OK, ApiError, Refused, exit_code

ROLLOUT_TIMEOUT_SECONDS = 180

DISABLED_DETAIL = ("eks.autoscaler is disabled in the rendered config: no AWS or Kubernetes call "
                   "was made and nothing was changed. Setting enabled=false does NOT uninstall an "
                   "already installed controller; remove it manually if that is intended.")

# manifest kind → detect_conflicts 가 쓰는 키.
_OBJECT_KEY = {"ServiceAccount": "serviceaccount", "ClusterRole": "clusterrole",
               "Role": "role", "ClusterRoleBinding": "clusterrolebinding",
               "RoleBinding": "rolebinding", "Deployment": "deployment"}


def _capacity_decision(config: dict, evidence: dict) -> dict:
    live = evidence["nodegroup"]["live_scaling"]
    live_min, live_max, live_desired = live["min_size"], live["max_size"], live["desired_size"]
    notes = []

    if config["max_nodes"] < live_desired:
        raise Refused("max_below_live_desired",
                      "config max_nodes {0} is below the live desired size {1}; applying it would "
                      "shrink the nodegroup".format(config["max_nodes"], live_desired),
                      config_max_nodes=config["max_nodes"], live_desired_size=live_desired)
    if config["max_nodes"] < live_max:
        raise Refused("max_decrease_refused",
                      "config max_nodes {0} is below the live maxSize {1}. Lowering the ceiling "
                      "races an in-flight scale-out, so a ceiling decrease is refused outright in "
                      "this scale-out-only phase".format(config["max_nodes"], live_max),
                      config_max_nodes=config["max_nodes"], live_max_size=live_max)

    target_min = config["min_nodes"]
    if target_min < live_min:
        notes.append("min_not_lowered: config min_nodes {0} is below the live minSize {1}; the "
                     "floor is left at {1} because lowering it is a capacity decrease this "
                     "runtime never performs".format(config["min_nodes"], live_min))
        target_min = live_min
    target_max = config["max_nodes"]
    if target_max < target_min:
        raise Refused("capacity_decrease_refused",
                      "the effective minSize {0} exceeds config max_nodes {1}".format(
                          target_min, target_max),
                      effective_min_size=target_min, config_max_nodes=target_max)

    if config["desired_nodes"] > live_desired:
        notes.append("desired_initial_only: config desired_nodes {0} is above the live desired "
                     "size {1}. desiredSize is never written here (a stale write could undo a "
                     "concurrent scale-out); desired_nodes only seeds nodegroup creation, and "
                     "raising minSize to {2} is what lifts live capacity."
                     .format(config["desired_nodes"], live_desired, target_min))
    if target_min > live_desired:
        notes.append("min_raise_grows_capacity: raising minSize to {0} will lift the live desired "
                     "size from {1}; this is a scale-out.".format(target_min, live_desired))

    changed = (target_min != live_min) or (target_max != live_max)
    return {"target_min_size": target_min, "target_max_size": target_max,
            "live_min_size": live_min, "live_max_size": live_max,
            "live_desired_size": live_desired,
            "desired_size_written": False, "changed": changed, "notes": notes}


def build_plan(config: dict, evidence: dict) -> dict:
    account_id = evidence["identity"]["account_id"]
    partition = evidence["partition"]
    capacity = _capacity_decision(config, evidence)
    role_name = evidence["iam_role"]["role_name"]
    role_arn = evidence["iam_role"]["role_arn"] or ident.iam_role_arn(account_id, role_name,
                                                                     partition)
    asg_arn = evidence["asg"]["asg_arn"]
    asg_name = evidence["asg"]["asg_name"]

    trust = manifests.trust_policy(account_id=account_id,
                                   oidc_host_path=evidence["cluster"]["oidc"]["host_path"],
                                   namespace=config["namespace"],
                                   service_account=ident.SA_NAME, partition=partition)
    policy = manifests.permission_policy(asg_arn)
    objects = manifests.kubernetes_objects(
        config=config, asg_name=asg_name, role_arn=role_arn,
        min_nodes=capacity["target_min_size"], max_nodes=capacity["target_max_size"])

    actions = []
    if evidence["iam_role"]["state"] == "absent":
        actions.append({"step": "create_iam_role", "target": role_name,
                        "reason": "the IRSA role for this cluster does not exist yet"})
    else:
        actions.append({"step": "ensure_iam_trust_policy", "target": role_name,
                        "reason": "re-assert the sub/aud scoped trust policy on the owned role"})
    actions.append({"step": "put_iam_inline_policy",
                    "target": role_name + "/" + ident.INLINE_POLICY_NAME,
                    "reason": "SetDesiredCapacity limited to the exact target ASG ARN"})
    if capacity["changed"]:
        actions.append({"step": "update_nodegroup_scaling", "target": config["nodegroup_name"],
                        "reason": "reconcile minSize/maxSize only; desiredSize is never written",
                        "min_size": capacity["target_min_size"],
                        "max_size": capacity["target_max_size"]})
    else:
        actions.append({"step": "update_nodegroup_scaling", "target": config["nodegroup_name"],
                        "reason": "minSize/maxSize already match the configured bounds",
                        "skip": True})
    for obj in objects:
        key = _OBJECT_KEY[obj["kind"]]
        state = (evidence["conflicts"]["objects"].get(key) or {}).get("state", "absent")
        actions.append({"step": "create_object" if state == "absent" else "replace_object",
                        "target": obj["kind"] + "/" + obj["metadata"]["name"],
                        "reason": ("absent, so it is created (AlreadyExists refuses a race)"
                                   if state == "absent" else
                                   "owned, so it is replaced under a resourceVersion precondition")})
    actions.append({"step": "wait_rollout",
                    "target": config["namespace"] + "/" + ident.DEPLOYMENT_NAME,
                    "reason": "the /health-check probe must pass, not just the container start",
                    "timeout_seconds": ROLLOUT_TIMEOUT_SECONDS})

    return {"capacity": capacity, "actions": actions,
            "iam": {"role_name": role_name, "role_arn": role_arn,
                    "inline_policy_name": ident.INLINE_POLICY_NAME,
                    "trust_policy": trust, "permission_policy": policy,
                    "role_state": evidence["iam_role"]["state"]},
            "autoscaling_group": {"name": asg_name, "arn": asg_arn},
            "controller_flags": manifests.ca_command(
                asg_name=asg_name, min_nodes=capacity["target_min_size"],
                max_nodes=capacity["target_max_size"], namespace=config["namespace"]),
            "kubernetes_objects": objects,
            "image": ident.image_reference(config["image_tag"])}


def _disabled(command: str) -> dict:
    """disabled 는 **오류가 아니라 의도된 상태**이므로 종료코드 0 이다.

    배포 스크립트가 autoscaler 를 끈 채로도 정상 진행해야 하기 때문이다. 대신 decision/
    reason 이 'disabled' 로 남아 호출자가 '설치됐다' 와 구별할 수 있고, 끔(false)이 기존
    설치를 제거하지 않는다는 사실을 detail 에 명시한다.
    """
    return {"command": command, "decision": "disabled", "reason": "disabled",
            "detail": DISABLED_DETAIL, "live_calls": 0, "mutations": 0,
            "uninstall_performed": False, "exit_code": EXIT_OK}


def run_validate(config: dict) -> dict:
    """완전 오프라인. AWS/kubectl 을 **한 번도** 호출하지 않는다."""
    if not config["enabled"]:
        body = _disabled("validate")
        body["config"] = dict(config)
        return body
    return {"command": "validate", "decision": "ok", "reason": "ok",
            "detail": ("config satisfies the offline contract; cluster version, nodegroup, ASG "
                       "ownership and image minor alignment are only verifiable on plan/apply"),
            "config": dict(config), "live_calls": 0,
            "image": ident.image_reference(config["image_tag"]),
            "expected_image_minor": ident.minor_version(config["image_tag"]),
            "notes": [manifests.SCALE_OUT_ONLY_NOTE, manifests.CA_SCOPE_NOTE],
            "exit_code": exit_code("ok")}


def run_plan(config: dict, *, aws, kube) -> dict:
    """읽기 전용. 변경 메서드를 호출하지 않는다(증거로 mutations==0 을 보고한다)."""
    if not config["enabled"]:
        return _disabled("plan")
    evidence = preflight.gather(config, aws=aws, kube=kube)
    plan = build_plan(config, evidence)
    return {"command": "plan", "decision": "ok", "reason": "planned",
            "detail": "read-only plan; nothing was changed",
            "config": dict(config), "evidence": evidence, "plan": plan,
            "mutations": len(aws.mutations) + len(kube.mutations),
            "exit_code": exit_code("planned")}


def _recheck_before_write(config: dict, evidence: dict, plan: dict, *, aws, kube) -> dict:
    """변경 직전 재확인. plan 읽기와 쓰기 사이에 누가 움직였으면 멈춘다."""
    nodegroup = preflight.inspect_nodegroup(config, aws)
    if nodegroup["asg_name"] != evidence["nodegroup"]["asg_name"]:
        raise Refused("live_state_drifted",
                      "the nodegroup now resolves to a different Auto Scaling group")
    asg = preflight.inspect_asg(config, aws, asg_name=nodegroup["asg_name"],
                               account_id=evidence["identity"]["account_id"],
                               partition=evidence["partition"])
    if asg["asg_arn"] != evidence["asg"]["asg_arn"]:
        raise Refused("live_state_drifted", "the target ASG ARN changed between read and write")
    # kubeconfig 가 가리키는 클러스터가 그대로인지 다시 확인한 뒤에만 쓴다.
    preflight.verify_kube_context(kube, cluster=evidence["cluster"])
    conflicts = preflight.detect_conflicts(config, kube)
    if conflicts["controller_deployment"] != evidence["conflicts"]["controller_deployment"]:
        raise Refused("live_state_drifted",
                      "a concurrent installer changed the controller deployment between the "
                      "preflight read and the write")

    live_now = nodegroup["live_scaling"]
    if live_now["max_size"] != plan["capacity"]["live_max_size"] or \
            live_now["min_size"] != plan["capacity"]["live_min_size"]:
        raise Refused("live_state_drifted",
                      "nodegroup minSize/maxSize changed between the plan read and the write",
                      planned_from={"min_size": plan["capacity"]["live_min_size"],
                                    "max_size": plan["capacity"]["live_max_size"]},
                      observed={"min_size": live_now["min_size"],
                                "max_size": live_now["max_size"]})
    if plan["capacity"]["target_max_size"] < live_now["desired_size"]:
        raise Refused("max_below_live_desired",
                      "the live desired size grew to {0}, above the configured max_nodes "
                      "{1}".format(live_now["desired_size"], config["max_nodes"]),
                      live_desired_size=live_now["desired_size"])
    return {"nodegroup": nodegroup, "asg": asg, "conflicts": conflicts}


def run_apply(config: dict, *, aws, kube, approve: bool) -> dict:
    """``--approve`` 없이는 아무 것도 하지 않는다."""
    if not config["enabled"]:
        return _disabled("apply")
    if not approve:
        return {"command": "apply", "decision": "blocked", "reason": "approval_required",
                "detail": "apply requires an explicit --approve flag from the deployment caller",
                "mutations": 0, "exit_code": exit_code("approval_required")}

    evidence = preflight.gather(config, aws=aws, kube=kube)
    plan = build_plan(config, evidence)
    recheck = _recheck_before_write(config, evidence, plan, aws=aws, kube=kube)

    performed = []
    role_name = plan["iam"]["role_name"]
    if plan["iam"]["role_state"] == "absent":
        role = aws.create_role(role_name=role_name,
                               assume_role_policy=plan["iam"]["trust_policy"],
                               tags=ident.iam_tags(config["cluster_name"],
                                                   config["nodegroup_name"]),
                               description="DBOps scale-out-only cluster-autoscaler IRSA role")
        role_arn = str(role.get("Arn") or plan["iam"]["role_arn"])
        performed.append({"step": "create_iam_role", "target": role_name, "result": "created"})
    else:
        aws.update_assume_role_policy(role_name=role_name,
                                      assume_role_policy=plan["iam"]["trust_policy"])
        role_arn = plan["iam"]["role_arn"]
        performed.append({"step": "ensure_iam_trust_policy", "target": role_name,
                          "result": "asserted"})

    aws.put_role_policy(role_name=role_name, policy_name=ident.INLINE_POLICY_NAME,
                        policy=plan["iam"]["permission_policy"])
    performed.append({"step": "put_iam_inline_policy",
                      "target": role_name + "/" + ident.INLINE_POLICY_NAME,
                      "result": "asserted"})

    if plan["capacity"]["changed"]:
        aws.update_nodegroup_scaling(cluster_name=config["cluster_name"],
                                     nodegroup_name=config["nodegroup_name"],
                                     min_size=plan["capacity"]["target_min_size"],
                                     max_size=plan["capacity"]["target_max_size"])
        performed.append({"step": "update_nodegroup_scaling", "target": config["nodegroup_name"],
                          "result": "updated",
                          "min_size": plan["capacity"]["target_min_size"],
                          "max_size": plan["capacity"]["target_max_size"],
                          "desired_size_written": False})
    else:
        performed.append({"step": "update_nodegroup_scaling", "target": config["nodegroup_name"],
                          "result": "already_converged"})

    objects = manifests.kubernetes_objects(
        config=config, asg_name=plan["autoscaling_group"]["name"], role_arn=role_arn,
        min_nodes=plan["capacity"]["target_min_size"],
        max_nodes=plan["capacity"]["target_max_size"])
    live_objects = recheck["conflicts"]["objects"]
    for obj in objects:
        key = _OBJECT_KEY[obj["kind"]]
        entry = live_objects.get(key) or {"state": "absent", "resource_version": ""}
        if entry.get("state") == "absent":
            kube.create_object(obj)
            performed.append({"step": "create_object",
                              "target": obj["kind"] + "/" + obj["metadata"]["name"],
                              "result": "created"})
        else:
            kube.replace_object(obj, resource_version=entry.get("resource_version") or "")
            performed.append({"step": "replace_object",
                              "target": obj["kind"] + "/" + obj["metadata"]["name"],
                              "result": "replaced",
                              "resource_version": entry.get("resource_version") or ""})

    rollout = kube.rollout_status(namespace=config["namespace"], name=ident.DEPLOYMENT_NAME,
                                 timeout_seconds=ROLLOUT_TIMEOUT_SECONDS)
    performed.append({"step": "wait_rollout",
                      "result": "complete" if rollout["complete"] else "incomplete",
                      "message": rollout["message"]})

    reason = "applied" if rollout["complete"] else "rollout_incomplete"
    return {"command": "apply", "decision": "ok" if rollout["complete"] else "blocked",
            "reason": reason,
            "detail": ("the scale-out-only controller is applied and its /health-check probe "
                       "reports available" if rollout["complete"] else
                       "AWS and Kubernetes objects were applied but the controller did not become "
                       "available within the rollout timeout"),
            "config": dict(config), "evidence": evidence, "plan": plan,
            "performed": performed, "rollout": rollout, "iam_role_arn": role_arn,
            "mutations": len(aws.mutations) + len(kube.mutations),
            "exit_code": exit_code(reason)}


def run_status(config: dict, *, kube, aws=None) -> dict:
    """status 는 lead 측 diagnostics 모듈이 소유한다. 여기서는 읽기 전용으로 위임만 한다.

    disabled 여도 **건강하다고 보고하지 않는다**: 진단은 읽기 전용이므로 그대로 수행하고,
    autoscaler_enabled=false 를 함께 싣는다. 진단 모듈이 없으면 0 이 아니라 6 이다.
    """
    try:
        from . import diagnostics
    except ImportError:
        return {"command": "status", "decision": "blocked", "reason": "status_unavailable",
                "detail": "scripts/lib/dbops_autoscaler/diagnostics.py is not installed; status "
                          "cannot be reported and is never assumed healthy",
                "autoscaler_enabled": config["enabled"],
                "exit_code": exit_code("status_unavailable")}

    if hasattr(diagnostics, "run_status"):
        report = diagnostics.run_status(config, kube.runner_for_diagnostics())
    elif hasattr(diagnostics, "status_report"):
        diagnostic_config = dict(config, autoscaler_deployment_name=ident.DEPLOYMENT_NAME)
        report = diagnostics.status_report(
            diagnostic_config, kube_runner=_bare_argv_runner(kube, "kubectl"),
            aws_runner=_bare_argv_runner(aws, "aws"))
    else:
        return {"command": "status", "decision": "blocked", "reason": "status_unavailable",
                "detail": "diagnostics module exposes neither run_status nor status_report",
                "autoscaler_enabled": config["enabled"],
                "exit_code": exit_code("status_unavailable")}

    if not isinstance(report, dict):
        return {"command": "status", "decision": "blocked", "reason": "status_unavailable",
                "detail": "diagnostics returned a non-dict report",
                "autoscaler_enabled": config["enabled"],
                "exit_code": exit_code("status_unavailable")}

    body = dict(report)
    body["command"] = "status"
    body["autoscaler_enabled"] = config["enabled"]
    # 진단이 명시한 exit_code 는 그대로 존중한다. 없거나 범위를 벗어나면 reason/health 로
    # 매핑하고, 매핑되지 않는 값은 조용히 0 이 되지 않는다.
    declared = report.get("exit_code")
    if type(declared) is int and declared in (0, 2, 3, 4, 5, 6):
        body["exit_code"] = declared
    else:
        reasons = report.get("reasons")
        reason = (str(reasons[0]) if isinstance(reasons, list) and reasons
                  else str(report.get("reason") or report.get("health") or "unknown"))
        body["exit_code"] = exit_code(reason)
    body.setdefault("reason", str(report.get("health") or "unknown"))
    body.setdefault("decision", "ok" if body["exit_code"] == 0 else "blocked")
    return body


def _bare_argv_runner(client, binary: str):
    """diagnostics 가 바이너리 없는 argv 를 넘기는 변형 계약을 지원하는 어댑터."""
    if client is None:
        return None
    if not hasattr(client, "runner_for_diagnostics"):
        raise ApiError("the {0} client cannot expose a read-only runner".format(binary))
    base = client.runner_for_diagnostics()
    def run(argv, *, stdin=None, timeout=None):
        return base(list(argv), stdin=stdin, timeout=timeout)
    return run
