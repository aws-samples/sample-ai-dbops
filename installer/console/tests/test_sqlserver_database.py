import ast
import importlib.util
import os
from pathlib import Path
import re
import shutil
import functools
import subprocess
import types
import unittest

import yaml

INSTALLER = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("sqlserver_configgen", INSTALLER / "console/lib/configgen.py")
configgen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(configgen)

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


MONITOR_SM_ARN = "arn:aws:secretsmanager:us-west-2:123456789012:secret:monitor-AbCdEf"     # 가짜 ARN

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


class SqlServerDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.draft = configgen.default_draft()
        self.draft.update(aws_region="us-west-2", aws_account_id="123456789012", project_name="acme-dbmon")
        self.draft["eks"].update(mode="existing", vpc_id="vpc-0123", subnet_ids=["subnet-a", "subnet-b"])
        self.db = {"engine": "sqlserver", "name": "orders-db", "endpoint": "orders.example.com",
                   "username": "monitor", "secret_arn": MONITOR_SM_ARN}
        self.draft["databases"] = [self.db]
        self.example = yaml.safe_load((INSTALLER / "config.example.yaml").read_text(encoding="utf-8"))

    def test_sqlserver_database_roundtrips_through_generated_yaml(self):
        self.db["database"] = "Orders_2026.v1-live"
        self.assertEqual(configgen.validate(self.draft), [])
        parsed = yaml.safe_load(configgen.to_yaml(configgen.build(self.draft, self.example)))
        self.assertEqual(parsed["databases"]["rds_sqlserver"][0]["database"], "Orders_2026.v1-live")
        self.assertEqual(self.example["databases"]["rds_sqlserver"], [])

    def test_missing_or_empty_database_keeps_login_default(self):
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    self.db["database"] = ""
                self.assertEqual(configgen.validate(self.draft), [])
                parsed = yaml.safe_load(configgen.to_yaml(configgen.build(self.draft, self.example)))
                self.assertNotIn("database", parsed["databases"]["rds_sqlserver"][0])

    def test_other_engines_reject_the_database_key(self):
        for engine, config_key in configgen.ENGINE_KEYS.items():
            if engine == "sqlserver":
                continue
            for value in ("Orders", ""):
                with self.subTest(engine=engine, value=value):
                    self.db.update(engine=engine, database=value)
                    self.assertIn("databases[0].database", {e["field"] for e in configgen.validate(self.draft)})
                    self.assertNotIn("database", configgen.build(self.draft, self.example)["databases"][config_key][0])

    def test_database_shape_requires_a_string_even_in_incomplete_drafts(self):
        for value in (None, True, 0, 1.5, [], {}):
            with self.subTest(value=value):
                draft = {"databases": [{"database": value}]}
                expected = [{"field": "databases[0].database", "message": "문자열이어야 합니다"}]
                self.assertEqual(configgen.shape_errors(draft), expected)
                self.assertEqual(configgen.validate(draft), expected)

    def test_database_name_boundaries_and_unsafe_values(self):
        for value in ("A", "0", "_", "master", "Orders_2026.v1-live", "A" * 128):
            with self.subTest(valid=value):
                self.db["database"] = value
                self.assertEqual(configgen.validate(self.draft), [])
        for value in ("A" * 129, ".orders", "-orders", " orders", "orders ", "a b", "a/b", "a\\b",
                      "a&encrypt=false", "a?x=1", "a=b", "a:1", "a;DROP", "a\x27", "a\"", "a%20b",
                      "a\n", "a\r", "a\t", "a\x00", "주문", "订单", "café"):
            with self.subTest(invalid=value):
                self.db["database"] = value
                self.assertIn("databases[0].database", {e["field"] for e in configgen.validate(self.draft)})

    def test_database_validation_matches_both_deploy_checks_in_bash(self):
        source = (INSTALLER / "deploy.sh").read_text(encoding="utf-8")
        patterns = re.findall(r"! \"\$(?:_ss_db|database)\" =~ ([^ ]+) \]\]", source)
        self.assertEqual(len(patterns), 2)
        self.assertEqual(patterns, [configgen.SQLSERVER_DATABASE_RE.pattern] * 2)
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        cases = ("", "A", "0", "_", "Orders_2026.v1-live", "A" * 128, "A" * 129,
                 ".orders", "-orders", "a&encrypt=false", "a b", "a/b", "a\n", "订单")
        for pattern in patterns:
            result = _run([bash, "-c", "while IFS= read -r -d \"\" value; do\n"
                                     "if [[ -z \"$value\" || \"$value\" =~ $TEST_PATTERN ]]; then echo yes; else echo no; fi\n"
                                     "done"], input="\0".join(cases) + "\0",
                                    env={**os.environ, "TEST_PATTERN": pattern},
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            answers = result.stdout.splitlines()
            self.assertEqual(len(answers), len(cases))
            for value, answer in zip(cases, answers):
                with self.subTest(value=value, pattern=pattern):
                    self.db["database"] = value
                    self.assertEqual(configgen.validate(self.draft) == [], answer == "yes")

    def test_console_render_config_preserves_target_database(self):
        source = (INSTALLER / "console/server.py").read_text(encoding="utf-8")
        render = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "render_config")
        scope = {"configgen": configgen, "example_config": lambda: self.example, "generated": lambda name: None,
                 "DEPLOYED": INSTALLER / "nonexistent-fixture-deployed.json", "json": __import__("json")}
        _define_function(render, "server.py", scope)
        self.db["database"] = "Orders"
        parsed = yaml.safe_load(configgen.to_yaml(scope["render_config"](self.draft)))
        self.assertEqual(parsed["databases"]["rds_sqlserver"][0]["database"], "Orders")


if __name__ == "__main__":
    unittest.main()
