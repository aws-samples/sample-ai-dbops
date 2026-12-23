"""kubectl 경계. 비밀값은 표준입력으로만 전달하고 임시파일을 만들지 않는다."""
import json

from .errors import DeployError


class Kube:
    def __init__(self, runner, namespace, kubeconfig=None, dumper=None):
        self.runner, self.namespace, self.kubeconfig = runner, namespace, kubeconfig
        self.dumper = dumper  # yaml.safe_dump_all 주입(테스트에서 교체 가능)

    def base(self, *args):
        argv = ["kubectl"]
        if self.kubeconfig:
            argv += ["--kubeconfig", str(self.kubeconfig)]
        return argv + list(args)

    def get_json(self, reference, namespaced=True, check=True):
        argv = self.base("get", reference, "--output", "json")
        if namespaced:
            argv += ["--namespace", self.namespace]
        result = self.runner.run(argv, check=False)
        if result.code != 0:
            if check:
                raise DeployError("kubectl_get_failed", reference + " 조회 실패", (result.err.strip() or "")[:600])
            return None
        try:
            return json.loads(result.out)
        except ValueError:
            raise DeployError("kubectl_output_invalid", reference + " 출력을 JSON 으로 해석할 수 없습니다.", "kubectl 버전을 확인하세요.") from None

    def apply(self, documents, dry_run=None):
        """documents(list[dict]) 를 표준입력으로 적용한다. dry_run='server'|'client'|None."""
        if self.dumper is None:
            raise DeployError("yaml_dumper_missing", "YAML 직렬화기가 주입되지 않았습니다.", "deploy.py 가 PyYAML 의 safe_dump_all 을 주입합니다. PyYAML 을 설치하세요.")
        payload = self.dumper(documents)
        argv = self.base("apply", "--filename", "-", "--namespace", self.namespace)
        if dry_run:
            argv += ["--dry-run=" + dry_run]
        result = self.runner.run(argv, stdin=payload)
        return result.out.strip()

    def apply_secret(self, name, string_data, labels, dry_run=None):
        """Secret 을 표준입력으로 적용한다. 값은 로그·명령행·파일에 남기지 않는다."""
        document = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name, "namespace": self.namespace, "labels": dict(labels)},
            "type": "Opaque",
            "stringData": dict(string_data),
        }
        if self.dumper is None:
            raise DeployError("yaml_dumper_missing", "YAML 직렬화기가 주입되지 않았습니다.", "PyYAML 을 설치하세요.")
        payload = self.dumper([document])
        argv = self.base("apply", "--filename", "-", "--namespace", self.namespace)
        if dry_run:
            argv += ["--dry-run=" + dry_run]
        result = self.runner.run(argv, stdin=payload, secret_stdin=True)
        return result.out.strip()

    def rollout_status(self, deployment="deployment/dbops-console", timeout="300s"):
        result = self.runner.run(
            self.base("rollout", "status", deployment, "--namespace", self.namespace, "--timeout", timeout),
            check=False,
        )
        return result.code == 0, (result.out.strip() + "\n" + result.err.strip()).strip()

    def secret_exists(self, name):
        return self.get_json("secret/" + name, check=False) is not None
