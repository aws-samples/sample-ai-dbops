"""최대 노드 수가 **파라미터**임을 끝단까지 증명한다. 5 는 기본값이고 상한이 아니다.

사용자 결정(resumption-20261105/MAX_NODES_DECISION_ko.md): 초기 3대, 기본 최대 총 5대는
기본값이며 최대값은 파라미터로 조정할 수 있어야 한다. 그래서 비기본값(8)을 넣었을 때
렌더 -> 설정검증 -> 노드그룹 경계 -> cluster-autoscaler ``--nodes=min:max:ASG`` 까지 전부
8 로 도달하는지 본다. 동시에 최소 3 / 초기 3 / 축소 거부는 그대로여야 한다.

실 AWS/EKS/DB 호출 없음: 런타임은 형제 모듈의 FakeWorld, 설치 스크립트는 원문 토큰 +
envsubst 치환 에뮬레이션(순수 파이썬)으로만 검사한다. bash 는 기존 shell 테스트의
python3 스텁 하네스만 재사용한다.
"""
import ast
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stdout

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
LIB = SCRIPTS / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from dbops_autoscaler import config as config_module
from dbops_autoscaler import manifests
from dbops_autoscaler.errors import ConfigError

RENDERER_PATH = SCRIPTS / "render-autoscaler-config.py"
_spec = importlib.util.spec_from_file_location("autoscaler_renderer_max", str(RENDERER_PATH))
renderer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(renderer)

NON_DEFAULT_MAX = 8


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def _sibling(module_name, alias):
    """형제 테스트 파일을 fixture 모듈로 로드한다. TestCase 는 가져오지 않는다."""
    spec = importlib.util.spec_from_file_location(
        alias, str(Path(__file__).resolve().parent / (module_name + ".py")))
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


live = _sibling("test_autoscaler_runtime_live", "autoscaler_live_fixtures_max")
shell = _sibling("test_autoscaler_shell_lead", "autoscaler_shell_fixtures_max")


def render_args(**overrides):
    values = dict(enabled="true", cluster_name="test-eks", nodegroup_name="monitoring-nodes",
                  region="ap-northeast-2", account_id="", min_nodes="3", desired_nodes="3",
                  max_nodes="5", image_tag="v1.35.0")
    values.update(overrides)
    return type("Args", (), values)


def expand(template, variables):
    """envsubst 와 같은 범위로 ``${NAME}`` / ``${NAME:-default}`` 만 치환한다."""
    def replace(match):
        name, default = match.group(1), match.group(3)
        if name in variables:
            return str(variables[name])
        if default is not None:
            return default
        return ""
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}", replace, template)


class RendererMaxParameterTests(unittest.TestCase):
    def test_default_is_five_but_not_a_ceiling(self):
        self.assertEqual(renderer.build_config(render_args())["max_nodes"], 5)
        for value in (6, NON_DEFAULT_MAX, 12, 40, config_module.MAX_NODES_CEILING):
            with self.subTest(max_nodes=value):
                built = renderer.build_config(render_args(max_nodes=str(value)))
                self.assertEqual(built["max_nodes"], value)
                self.assertEqual((built["min_nodes"], built["desired_nodes"]), (3, 3))

    def test_minimum_and_initial_stay_three(self):
        for bad in ("2", "1", "0"):
            with self.subTest(min_nodes=bad), self.assertRaises(ValueError):
                renderer.build_config(render_args(min_nodes=bad))
        self.assertEqual(renderer.build_config(render_args())["desired_nodes"], 3)

    def test_above_ceiling_is_refused(self):
        over = str(config_module.MAX_NODES_CEILING + 1)
        with self.assertRaises(ValueError):
            renderer.build_config(render_args(max_nodes=over))

    def test_renderer_bounds_match_the_library_validator(self):
        """두 검증기(렌더 스크립트 / config.py)의 하한·상한이 갈라지지 않게 고정한다."""
        tree = ast.parse(RENDERER_PATH.read_text(encoding="utf-8"))
        bounds = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and len(node.comparators) >= 4:
                parts = [node.left] + list(node.comparators)
                bounds = [part.value for part in parts if isinstance(part, ast.Constant)]
        self.assertEqual(bounds, [config_module.MIN_NODES_FLOOR,
                                  config_module.MAX_NODES_CEILING])

    def test_library_validator_accepts_non_default_max(self):
        body = renderer.build_config(render_args(max_nodes=str(NON_DEFAULT_MAX)))
        validated = config_module.validate(dict(body))
        self.assertEqual(validated["max_nodes"], NON_DEFAULT_MAX)
        with self.assertRaises(ConfigError):
            config_module.validate(dict(body, max_nodes=config_module.MAX_NODES_CEILING + 1))

    def test_cli_round_trip_writes_the_non_default_max(self):
        out = Path(os.path.expanduser("~/.aki/tmp/dbops-autoscaler-tests"))
        out.mkdir(parents=True, exist_ok=True)
        target = out / "max-parameter-config.json"
        code = renderer.main(["--enabled", "true", "--cluster-name", "test-eks",
                              "--nodegroup-name", "monitoring-nodes",
                              "--region", "ap-northeast-2",
                              "--max-nodes", str(NON_DEFAULT_MAX),
                              "--output", str(target)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["max_nodes"],
                         NON_DEFAULT_MAX)


class ControllerBoundTests(unittest.TestCase):
    """렌더된 max 가 노드그룹 경계와 CA 플래그까지 그대로 도달한다."""

    def plan(self, world, **config_overrides):
        config = live.write_config(dict(live.CONFIG, **config_overrides))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = live.main(["plan", "--config", config], runner=world.runner)
        return code, json.loads(buffer.getvalue())

    def test_non_default_max_reaches_nodegroup_and_ca_flags(self):
        world = live.FakeWorld(scaling={"minSize": 3, "maxSize": 3, "desiredSize": 3})
        code, report = self.plan(world, max_nodes=NON_DEFAULT_MAX)
        self.assertEqual(code, 0)
        plan = report["plan"]
        self.assertEqual(plan["capacity"]["target_max_size"], NON_DEFAULT_MAX)
        self.assertEqual(plan["capacity"]["target_min_size"], 3)
        self.assertIs(plan["capacity"]["desired_size_written"], False)
        self.assertIn("--nodes=3:%d:%s" % (NON_DEFAULT_MAX, live.ASG),
                      plan["controller_flags"])
        scaling_actions = [a for a in plan["actions"] if a["step"] == "update_nodegroup_scaling"]
        self.assertEqual([a.get("max_size") for a in scaling_actions], [NON_DEFAULT_MAX])
        deployment = [o for o in plan["kubernetes_objects"] if o["kind"] == "Deployment"][0]
        command = deployment["spec"]["template"]["spec"]["containers"][0]["command"]
        self.assertIn("--nodes=3:%d:%s" % (NON_DEFAULT_MAX, live.ASG), command)
        self.assertEqual(world.mutations, [])

    def test_apply_writes_the_non_default_ceiling_only(self):
        world = live.FakeWorld(scaling={"minSize": 3, "maxSize": 3, "desiredSize": 3})
        config = live.write_config(dict(live.CONFIG, max_nodes=NON_DEFAULT_MAX))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = live.main(["apply", "--config", config, "--approve"], runner=world.runner)
        self.assertEqual(code, 0, buffer.getvalue())
        updates = [c for c in world.calls if "update-nodegroup-config" in c]
        self.assertEqual(len(updates), 1)
        scaling = updates[0][updates[0].index("--scaling-config") + 1]
        self.assertEqual(scaling, "minSize=3,maxSize=%d" % NON_DEFAULT_MAX)
        self.assertNotIn("desiredSize", scaling)

    def test_lowering_a_live_ceiling_is_still_refused(self):
        """파라미터화가 '축소 허용' 을 뜻하지 않는다. 라이브 max 보다 낮은 값은 거부다."""
        world = live.FakeWorld(scaling={"minSize": 3, "maxSize": 10, "desiredSize": 4})
        config = live.write_config(dict(live.CONFIG, max_nodes=NON_DEFAULT_MAX))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = live.main(["apply", "--config", config, "--approve"], runner=world.runner)
        self.assertEqual(code, 4, buffer.getvalue())
        self.assertEqual(json.loads(buffer.getvalue())["reason"], "max_decrease_refused")
        self.assertEqual(world.mutations, [])

    def test_ca_command_pins_one_asg_at_any_max(self):
        command = manifests.ca_command(asg_name="eks-ng-1", min_nodes=3,
                                       max_nodes=NON_DEFAULT_MAX, namespace="kube-system")
        self.assertIn("--nodes=3:%d:eks-ng-1" % NON_DEFAULT_MAX, command)
        self.assertEqual(len([flag for flag in command if flag.startswith("--nodes=")]), 1)
        self.assertNotIn("--node-group-auto-discovery", " ".join(command))
        self.assertIn("--scale-down-enabled=false", command)


class ShellMaxPropagationTests(unittest.TestCase):
    """공용 bash 헬퍼가 비기본 max 를 그대로 렌더 인자로 넘긴다(python3 는 스텁)."""

    HARNESS = shell.HARNESS.replace("DBOPS_CA_MAX=5",
                                    "DBOPS_CA_MAX=%d" % NON_DEFAULT_MAX)

    def test_non_default_max_reaches_render_argv(self):
        self.assertIn("DBOPS_CA_MAX=%d" % NON_DEFAULT_MAX, self.HARNESS)
        # M1/M3 repair: 분기 입력은 `-c` 뒤 위치인자로 고정하고, 환경은 화이트리스트만 넘긴다.
        argv = shell.bash_argv(ROOT.as_posix(), "dbops_autoscaler_prepare", "",
                               harness=self.HARNESS)
        proc = _run_argv(argv, env=shell.minimal_env(),
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("|<--max-nodes>|<%d>" % NON_DEFAULT_MAX, proc.stdout)
        self.assertIn("|<--min-nodes>|<3>", proc.stdout)
        self.assertIn("|<--desired-nodes>|<3>", proc.stdout)


class StageMaxParameterTests(unittest.TestCase):
    """설치기(stage)에서도 max 가 하드코딩이 아니라 설정값으로 흐르는지 본다."""

    def setUp(self):
        self.prod = (ROOT / "deploy.sh").exists()
        if not self.prod:
            self.skipTest("candidate tree has no installer; stage wiring is asserted in the "
                          "edition repositories")
        self.source = (ROOT / "deploy.sh").read_text(encoding="utf-8-sig")

    def test_installer_has_no_hardcoded_ceiling(self):
        self.assertNotIn("maxSize: 5", self.source)
        self.assertNotIn("--max-nodes 5", self.source)
        self.assertNotRegex(self.source, r"DBOPS_CA_MAX=[\"']?[0-9]")

    def test_max_is_bound_to_the_autoscaler_helper(self):
        self.assertIn('DBOPS_CA_MAX="${EKS_NODE_MAX}"', self.source)
        self.assertIn('DBOPS_CA_MIN="${EKS_NODE_MIN}"', self.source)

    def test_non_default_max_reaches_the_nodegroup_template(self):
        if self.prod:
            assignments = dict(re.findall(
                r"^\s*([A-Z_][A-Z0-9_]*)=\$\(yq '([^']+)' \"\$CONFIG_FILE\"\)\s*$",
                self.source, re.M))
            self.assertEqual(assignments.get("EKS_NODE_MAX"), ".eks.node_max")
            self.assertEqual(assignments.get("EKS_NODE_MIN"), ".eks.node_min")
            template = self.source[self.source.index('cat > "$eksctl_config" <<EOF'):]
            template = template[:template.index("\nEOF\n")]
            self.assertIn("maxSize: ${EKS_NODE_MAX}", template)
            for rel in ("config.yaml", "config.example.yaml"):
                with self.subTest(config=rel):
                    text = (ROOT / rel).read_text(encoding="utf-8-sig")
                    self.assertRegex(text, r"\n  node_max: 5\b")
                    bumped = re.sub(r"\n  node_max: 5\b",
                                    "\n  node_max: %d" % NON_DEFAULT_MAX, text)
                    value = re.search(r"\n  node_max: ([0-9]+)", bumped).group(1)
                    rendered = expand(template, {"EKS_NODE_MAX": value, "EKS_NODE_MIN": "3",
                                                 "EKS_NODE_COUNT": "3"})
                    self.assertIn("maxSize: %d" % NON_DEFAULT_MAX, rendered)
                    self.assertIn("minSize: 3", rendered)
                    self.assertIn("desiredCapacity: 3", rendered)

    def test_default_without_any_override_is_three_three_five(self):
        if self.prod:
            for rel in ("config.yaml", "config.example.yaml"):
                text = (ROOT / rel).read_text(encoding="utf-8-sig")
                with self.subTest(config=rel):
                    self.assertRegex(text, r"\n  node_min: 3\b")
                    self.assertRegex(text, r"\n  node_count: 3\b")
                    self.assertRegex(text, r"\n  node_max: 5\b")
        else:
            for name, default in (("EKS_NODE_MIN", "3"), ("EKS_NODE_COUNT", "3"),
                                  ("EKS_NODE_MAX", "5")):
                with self.subTest(variable=name):
                    self.assertIn("${%s:-%s}" % (name, default), self.source)


if __name__ == "__main__":
    unittest.main()
