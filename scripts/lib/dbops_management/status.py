"""배포 상태 판정. '롤아웃 성공' 과 '수동 AI 진단 사용 가능' 을 분리해서 보고한다.

exit code 계약(루트 훅 분기용):
  0  설치 구성 확인 — 최신 세대 롤아웃 + replicas>0 + PVC Bound + Secret + 수동 AI 진단 구성됨
     (UI 로그인·AI 진단 실동작 성공을 뜻하지 않는다. TCP 프로브는 포트 응답만 확인한다)
  20 미준비 — 롤아웃/PVC 문제(배포가 동작하지 않는다)
  60 미완료 — 서비스는 떴지만 수동 AI 진단이 구성되지 않았다('성공' 으로 집계하지 말 것)
"""
import json

OK, NOT_READY, INCOMPLETE = 0, 20, 60


class Status:
    def __init__(self, kube):
        self.kube = kube

    def collect(self):
        report = {"deployment": None, "pvc": None, "secrets": {}, "manual_ai": None, "notes": []}
        deployment = self.kube.get_json("deployment/dbops-console", check=False)
        if deployment is None:
            report["notes"].append("Deployment dbops-console 이 없습니다(배포 전).")
        else:
            spec = deployment.get("spec", {})
            state = deployment.get("status", {})
            annotations = (spec.get("template", {}).get("metadata", {}) or {}).get("annotations", {}) or {}
            desired = spec.get("replicas")
            available = state.get("availableReplicas", 0) or 0
            generation = (deployment.get("metadata") or {}).get("generation")
            observed = state.get("observedGeneration")
            # replicas 0 은 '준비됨' 이 아니다. 또한 컨트롤러가 아직 최신 spec 을 보지 못한
            # (generation != observedGeneration) 상태를 Ready 로 읽지 않는다
            current = generation is not None and observed is not None and generation == observed
            report["deployment"] = {
                "replicas_desired": desired,
                "replicas_available": available,
                "generation": generation,
                "observed_generation": observed,
                "up_to_date": current,
                "ready": bool(desired) and available == desired and current,
                "image": ((spec.get("template", {}).get("spec", {}) or {}).get("containers") or [{}])[0].get("image"),
                "bundle_hash": annotations.get("dbops.aws/bundle-hash"),
                "config_hash": annotations.get("dbops.aws/config-hash"),
                "conditions": [
                    {"type": item.get("type"), "status": item.get("status"), "reason": item.get("reason"), "message": item.get("message")}
                    for item in state.get("conditions") or []
                ],
            }
        pvc = self.kube.get_json("pvc/dbops-console-state", check=False)
        if pvc is None:
            report["notes"].append("PVC dbops-console-state 이 없습니다(배포 전).")
        else:
            phase = (pvc.get("status") or {}).get("phase")
            report["pvc"] = {"phase": phase, "bound": phase == "Bound", "storage_class": (pvc.get("spec") or {}).get("storageClassName")}
            if phase == "Pending":
                report["notes"].append("PVC 가 Pending 입니다 — StorageClass 의 CSI 드라이버/프로비저너를 확인하세요(배포는 완료가 아닙니다).")
        for name in ("dbops-console-admin", "dbops-console-tls"):
            report["secrets"][name] = self.kube.secret_exists(name)
        config_map = self.kube.get_json("configmap/dbops-console-config", check=False)
        if config_map is not None:
            report["manual_ai"] = self._manual_ai(config_map)
        else:
            report["notes"].append("ConfigMap dbops-console-config 이 없습니다 — 수동 AI 진단 구성 여부를 확인할 수 없습니다.")
        return report

    def _manual_ai(self, config_map):
        # render.py 의 계약: 활성 여부/백엔드는 metadata, 모델은 diagnosis 의 flat 키다.
        # 누락/잘못된 JSON 을 "운영자가 껐음" 으로 해석하지 않는다.
        info = {"enabled": None, "model_id": None, "backend_present": None, "reason": None}
        data = config_map.get("data") or {}
        if not isinstance(data, dict):
            info["reason"] = "ConfigMap data 형식을 확인할 수 없습니다."
            return info
        try:
            metadata = json.loads(data.get("deploy-metadata.json") or "{}")
        except (ValueError, TypeError):
            info["reason"] = "deploy-metadata.json 을 해석할 수 없습니다."
            return info
        if not isinstance(metadata, dict) or type(metadata.get("manual_ai_enabled")) is not bool:
            info["reason"] = "배포 메타데이터의 manual_ai_enabled 가 없거나 boolean 형식이 아닙니다."
            return info
        info["enabled"] = metadata["manual_ai_enabled"]
        info["backend_present"] = metadata.get("diagnosis_backend_present") is True
        info["bundle_hash"] = metadata.get("bundle_hash")
        if info["enabled"] is False:
            reason = metadata.get("manual_ai_disabled_reason")
            info["reason"] = reason if isinstance(reason, str) and reason.strip() else "배포 설정에서 manual_ai.enabled=false 로 지정했습니다."
            return info
        try:
            diagnosis = json.loads(data.get("diagnosis.json") or "{}")
        except (ValueError, TypeError):
            info["reason"] = "diagnosis.json 을 해석할 수 없습니다."
            return info
        if not isinstance(diagnosis, dict):
            info["reason"] = "diagnosis.json 의 최상위는 객체여야 합니다."
            return info
        if type(diagnosis.get("schema_version")) is not int or diagnosis["schema_version"] != 1:
            info["reason"] = "diagnosis.json 의 schema_version 이 없거나 지원하지 않는 값입니다."
            return info
        model_id = diagnosis.get("model_id")
        if not isinstance(model_id, str) or not model_id.strip():
            info["reason"] = "diagnosis.json 의 model_id 가 없거나 유효한 문자열이 아닙니다."
            return info
        info["model_id"] = model_id
        if not info["backend_present"]:
            info["reason"] = "배포 메타데이터에서 진단 백엔드 포함을 확인하지 못했습니다."
        return info

    def verdict(self, report):
        """(exit_code, 사람이 읽는 요약) 를 돌려준다."""
        lines = []
        deployment, pvc = report["deployment"], report["pvc"]
        if deployment is None or pvc is None:
            return NOT_READY, "배포된 리소스를 찾지 못했습니다(Deployment/PVC 없음). apply 를 먼저 실행하세요."
        lines.append("Deployment: " + ("Ready" if deployment["ready"] else "NOT Ready") + " (" + str(deployment["replicas_available"]) + "/" + str(deployment["replicas_desired"]) + ")")
        lines.append("Image: " + str(deployment["image"]))
        lines.append("PVC: " + str(pvc["phase"]))
        for name, present in report["secrets"].items():
            lines.append("Secret " + name + ": " + ("있음" if present else "없음"))
        if not deployment["up_to_date"]:
            lines.append("주의: Deployment generation " + str(deployment["generation"]) + " 에 대해 컨트롤러가 관측한 세대는 "
                         + str(deployment["observed_generation"]) + " 입니다(최신 spec 미반영).")
        manual = report["manual_ai"] or {}
        configured = manual.get("enabled") is True and bool(manual.get("model_id")) and manual.get("backend_present") is True
        if configured:
            lines.append("수동 AI 진단: 설치 구성됨 (model=" + str(manual.get("model_id")) + ") — 실제 진단 실행 성공은 별도 확인 필요")
        elif manual.get("enabled") is False:
            lines.append("수동 AI 진단: 미구성(의도적 비활성) — 이유: " + str(manual.get("reason")))
        else:
            lines.append("수동 AI 진단: 미완료(구성 확인 불가) — 이유: "
                         + str(manual.get("reason") or "배포 설정 또는 진단 백엔드 포함 여부를 확인하지 못했습니다."))
        for note in report["notes"]:
            lines.append("주의: " + note)
        if not deployment["ready"] or not pvc["bound"] or not all(report["secrets"].values()):
            return NOT_READY, "\n".join(lines + ["판정: 미준비 — 위 항목을 해결해야 콘솔을 사용할 수 없습니다."])
        if not configured:
            return INCOMPLETE, "\n".join(lines + ["판정: Pod 는 떠 있으나 수동 AI 진단이 미완료입니다(완료로 집계하지 마세요)."])
        return OK, "\n".join(lines + [
            "판정: 설치 구성 확인 — 리소스/이미지/진단 설정이 의도대로 배포되었습니다.",
            "      (TCP 프로브 Ready 는 포트 응답만 뜻합니다. UI 로그인·AI 진단 실제 동작은 포트포워드로 직접 확인해야 합니다.)",
        ])
