"""Offline checks for empty auto-discovery selection in the installer."""
import ast
import importlib.util
import os
from pathlib import Path
import re
import shutil
import functools
import subprocess
import sys
import types
import unittest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy.sh"
DISCOVERY = DEPLOY.parent / "auto-discovery/discovery.sh"

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _define_function(node, filename, scope):
    """ast 의 함수 정의 하나를 scope 를 전역 이름공간으로 하는 함수로 만들어 scope 에 넣는다 (exec 로 def 를 실행한 것과 같음).

    기본값 · 데코레이터가 없는 함수만 받는다."""
    if node.args.defaults or node.args.kw_defaults or node.decorator_list:
        raise ValueError("기본값 · 데코레이터가 없는 함수만 지원합니다")
    module_code = compile(ast.Module(body=[node], type_ignores=[]), filename, "exec")
    code = next(c for c in module_code.co_consts if isinstance(c, types.CodeType) and c.co_name == node.name)
    scope.setdefault("__builtins__", __builtins__)
    scope[node.name] = types.FunctionType(code, scope, node.name)
    return scope[node.name]


def function(source, name):
    match = re.search(r"^" + re.escape(name) + r"\(\) \{\n.*?^\}\n", source, re.M | re.S)
    if match is None:
        raise AssertionError("function %s is unavailable" % name)
    return match.group()


def bash_bin():
    return shutil.which("bash") or next((str(path) for path in (
        Path.home() / "AppData/Local/Programs/Git/bin/bash.exe",
        Path("C:/Program Files/Git/bin/bash.exe")) if path.is_file()), None)


class InstallerDiscoveryEngineSelection(unittest.TestCase):
    def test_installer_loads_explicit_empty_as_none_not_default(self):
        source = DEPLOY.read_text(encoding="utf-8")
        self.assertIn("_load_auto_discovery_engines", function(source, "load_config"))
        engine_loader = function(source, "_load_auto_discovery_engines")
        bash = bash_bin()
        self.assertIsNotNone(bash)
        script = '''set -euo pipefail
log_error(){ printf '%s\n' "$*" >&2; }
yq(){
    if [[ "$1" == -o=json ]]; then printf '%s\n' "$FAKE_JSON";
    else return 89; fi
}
python3(){ "$TEST_PYTHON" "$@"; }
CONFIG_FILE=offline-fixture
''' + engine_loader + '''
_load_auto_discovery_engines
printf '%s\n' "$AUTO_DISCOVERY_ENGINES"
'''
        cases = (("{}", "mysql postgresql"), ('{"enabled_engines":[]}', "none"),
                 ('{"enabled_engines":["mysql","redis"]}', "mysql redis"))
        for raw, expected in cases:
            with self.subTest(configured=raw):
                result = _run([bash, "-c", script], env={**os.environ, "FAKE_JSON": raw,
                                         "TEST_PYTHON": sys.executable}, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)
        for raw in ('{"enabled_engines":null}', 'false', '{"enabled_engines":["mysql","mysql"]}',
                    '{"enabled_engines":["oracle"]}'):
            with self.subTest(invalid=raw):
                result = _run([bash, "-c", script], env={**os.environ, "FAKE_JSON": raw,
                                         "TEST_PYTHON": sys.executable}, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('enabled_engines', result.stderr)

    def test_load_config_includes_engine_reader_for_existing_harness(self):
        source = DEPLOY.read_text(encoding="utf-8")
        self.assertIn("_load_auto_discovery_engines", function(source, "load_config"))
        self.assertIn("AUTO_DISCOVERY_ENGINES=", function(source, "_load_auto_discovery_engines"))

    def test_wizard_all_off_roundtrips_to_installer_config(self):
        spec = importlib.util.spec_from_file_location("offline_installer_configgen", DEPLOY.parent / "console/lib/configgen.py")
        configgen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(configgen)
        import yaml
        draft = configgen.default_draft()
        draft["addons"] = {"auto-discovery": {"enabled": False, "image": "", "enabled_engines": []}}
        self.assertEqual(configgen.shape_errors(draft), [])
        example = yaml.safe_load((DEPLOY.parent / "config.example.yaml").read_text(encoding="utf-8"))
        source = (DEPLOY.parent / "console/server.py").read_text(encoding="utf-8")
        render = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "render_config")
        scope = {"configgen": configgen, "example_config": lambda: example, "generated": lambda name: None,
                 "DEPLOYED": DEPLOY.parent / "nonexistent-fixture-deployed.json", "json": __import__("json")}
        _define_function(render, "server.py", scope)
        saved = scope["render_config"](draft)
        parsed = yaml.safe_load(configgen.to_yaml(saved))
        self.assertEqual(parsed["monitoring"]["auto_discovery"]["enabled_engines"], [])
        for engines in (["mysql", "mysql"], ["oracle"], None):
            with self.subTest(engines=engines):
                draft["addons"]["auto-discovery"]["enabled_engines"] = engines
                self.assertTrue(any(e["field"] == "addons.auto-discovery.enabled_engines" for e in configgen.shape_errors(draft)))

    def test_none_is_exclusive_and_disables_every_discovery_engine(self):
        source = DISCOVERY.read_text(encoding="utf-8")
        functions = "\n".join(function(source, name) for name in
                              ("_enabled_engines_is_none", "validate_enabled_engines", "engine_enabled"))
        bash = bash_bin()
        self.assertIsNotNone(bash)
        script = '''set -euo pipefail
_VALID_ENGINE_TOKENS="mysql postgresql sqlserver redis dynamodb"
log_error(){ printf '%s\n' "$*" >&2; }
''' + functions + '''
ENABLED_ENGINES=none
validate_enabled_engines
if engine_enabled mysql || engine_enabled redis; then exit 7; fi
ENABLED_ENGINES='mysql none'
if validate_enabled_engines; then exit 8; fi
'''
        result = _run([bash, "-c", script], env=os.environ.copy(),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--from-literal=enabled_engines="${AUTO_DISCOVERY_ENGINES}"',
                      DEPLOY.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
