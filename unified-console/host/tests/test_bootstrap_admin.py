"""No AWS calls: default-admin provider behaviour and its template resources."""
import copy
import importlib.util
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError


HERE = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


admin = load("bootstrap_admin_test", "bootstrap-admin.py")
resource_helper = load("admin_resources_test", "admin-resources.py")
GROUPS = ("dbops-approver", "dbops-installers", "dbops-central-admin")
FIXTURE_ADMIN_PW = "Fixture-Passw0rd!"


class UserNotFound(Exception):
    pass


class InvalidPassword(Exception):
    pass


class Cognito:
    exceptions = SimpleNamespace(
        UserNotFoundException=UserNotFound,
        InvalidPasswordException=InvalidPassword,
    )

    def __init__(self, existing=False):
        self.calls = []
        self.existing = existing
        self.status = "FORCE_CHANGE_PASSWORD"
        self.reject_password = False
        self.failing_group = None
        self.group_pages = [{"Groups": [{"GroupName": name} for name in GROUPS]}]

    def admin_get_user(self, **kwargs):
        self.calls.append(("admin_get_user", kwargs))
        if not self.existing:
            raise UserNotFound()
        return {"Username": "admin", "UserStatus": self.status}

    def get_paginator(self, name):
        assert name == "admin_list_groups_for_user"

        def paginate(**kwargs):
            self.calls.append(("admin_list_groups_for_user", kwargs))
            return iter(self.group_pages)
        return SimpleNamespace(paginate=paginate)

    def admin_create_user(self, **kwargs):
        self.calls.append(("admin_create_user", kwargs))
        if self.reject_password:
            raise InvalidPassword("policy details that include the password")
        self.existing = True
        return {"User": {"Username": "admin", "UserStatus": "FORCE_CHANGE_PASSWORD"}}

    def admin_add_user_to_group(self, **kwargs):
        self.calls.append(("admin_add_user_to_group", kwargs))
        if kwargs["GroupName"] == self.failing_group:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "private"}},
                              "AdminAddUserToGroup")
        return {}

    def names(self):
        return [name for name, _ in self.calls]


def event(kind="Create"):
    return {
        "RequestType": kind, "RequestId": "request-1", "StackId": "stack-1",
        "LogicalResourceId": "BootstrapAdmin", "ResponseURL": "https://response.example.test/private",
        "ResourceProperties": {
            "UserPoolId": "ap-northeast-2_Example",
            "AdminEmail": "owner@example.com", "InitialPassword": FIXTURE_ADMIN_PW,
            "Groups": list(GROUPS),
        },
    }


class BootstrapTests(unittest.TestCase):
    def test_fresh_create_makes_one_temporary_user_then_grants_groups(self):
        cognito = Cognito()
        result = admin.bootstrap(event(), cognito=cognito)
        self.assertEqual(result["Status"], "Ready")
        self.assertTrue(result["Created"])
        create = next(values for name, values in cognito.calls if name == "admin_create_user")
        self.assertEqual(create["Username"], "admin")
        self.assertEqual(create["TemporaryPassword"], FIXTURE_ADMIN_PW)
        self.assertEqual(create["MessageAction"], "SUPPRESS")
        self.assertEqual({item["Name"]: item["Value"] for item in create["UserAttributes"]},
                         {"email": "owner@example.com", "email_verified": "true"})
        names = cognito.names()
        self.assertEqual(names.count("admin_create_user"), 1)
        self.assertLess(names.index("admin_create_user"), names.index("admin_add_user_to_group"))
        self.assertEqual([values["GroupName"] for name, values in cognito.calls
                          if name == "admin_add_user_to_group"], list(GROUPS))
        self.assertNotIn(FIXTURE_ADMIN_PW, json.dumps(result))

    def test_update_and_delete_never_call_aws_even_if_user_was_removed(self):
        for kind in ("Update", "Delete"):
            with self.subTest(kind=kind), patch.object(admin, "client", side_effect=AssertionError("AWS called")):
                result = admin.bootstrap(event(kind))
                self.assertEqual(result["Status"], "Preserved")

    def test_existing_admin_on_create_is_not_reset_or_granted_groups(self):
        for status in ("CONFIRMED", "FORCE_CHANGE_PASSWORD"):
            with self.subTest(status=status):
                cognito = Cognito(existing=True)
                cognito.status = status
                result = admin.bootstrap(event(), cognito=cognito)
                self.assertEqual(result["Status"], "Existing user preserved")
                self.assertFalse(result["Created"])
                self.assertEqual(cognito.names(), ["admin_get_user", "admin_list_groups_for_user"])

    def test_retried_create_with_partial_admin_setup_fails_without_restoring_permissions(self):
        for status, groups in (("RESET_REQUIRED", GROUPS), ("CONFIRMED", GROUPS[:2])):
            with self.subTest(status=status, groups=groups):
                cognito = Cognito(existing=True)
                cognito.status = status
                cognito.group_pages = [{"Groups": [{"GroupName": name} for name in groups]}]
                with self.assertRaisesRegex(admin.BootstrapError, "Existing admin setup is incomplete"):
                    admin.bootstrap(event(), cognito=cognito)
                self.assertEqual(cognito.names(), ["admin_get_user", "admin_list_groups_for_user"])

    def test_existing_admin_group_check_reads_all_pages(self):
        cognito = Cognito(existing=True)
        cognito.group_pages = [{"Groups": [{"GroupName": name}]} for name in ("unrelated",) + GROUPS]
        self.assertEqual(admin.bootstrap(event(), cognito=cognito)["Status"], "Existing user preserved")

    def test_invalid_inputs_fail_before_any_aws_call(self):
        cases = (
            ("AdminEmail", "", "AdminEmail"), ("AdminEmail", "admin", "AdminEmail"),
            ("AdminEmail", "a@example.com\ninjected", "AdminEmail"),
            ("AdminEmail", "a,b@example.com", "AdminEmail"),
            ("InitialPassword", "", "AdminPassword"), ("InitialPassword", None, "AdminPassword"),
            ("Groups", list(GROUPS[:2]), "three valid"), ("Groups", [GROUPS[0]] * 3, "distinct"),
            ("UserPoolId", "not a pool", "user pool ID"),
        )
        for key, value, message in cases:
            with self.subTest(key=key, value=value):
                request, cognito = event(), Cognito()
                request["ResourceProperties"][key] = value
                with self.assertRaisesRegex(admin.BootstrapError, message):
                    admin.bootstrap(request, cognito=cognito)
                self.assertEqual(cognito.calls, [])

    def test_policy_rejection_is_explained_without_echoing_the_password(self):
        cognito = Cognito()
        cognito.reject_password = True
        with self.assertRaises(admin.BootstrapError) as caught:
            admin.bootstrap(event(), cognito=cognito)
        self.assertIn("password policy", str(caught.exception))
        self.assertNotIn(FIXTURE_ADMIN_PW, str(caught.exception))
        self.assertNotIn("admin_add_user_to_group", cognito.names())

    def test_group_failure_is_reported_and_retry_does_not_reset_the_user(self):
        cognito = Cognito()
        cognito.failing_group = GROUPS[1]
        with self.assertRaises(ClientError):
            admin.bootstrap(event(), cognito=cognito)
        cognito.group_pages = [{"Groups": [{"GroupName": GROUPS[0]}]}]
        cognito.calls.clear()
        with self.assertRaisesRegex(admin.BootstrapError, "incomplete"):
            admin.bootstrap(event(), cognito=cognito)
        self.assertNotIn("admin_create_user", cognito.names())

    def test_cloudformation_failure_redacts_aws_details_and_preserves_physical_id(self):
        request = event()
        request["PhysicalResourceId"] = "existing-physical-id"
        failure = ClientError({"Error": {"Code": "InvalidParameterException",
                                        "Message": "https://private/secret-password-token"}},
                              "AdminCreateUser")
        responses = []
        with patch.object(admin, "bootstrap", side_effect=failure), patch.object(
                admin, "put", side_effect=lambda *args: responses.append(args)):
            result = admin.lambda_handler(request, None)
        self.assertEqual(result, {"Status": "FAILED"})
        response = json.loads(responses[0][1])
        self.assertEqual(response["PhysicalResourceId"], "existing-physical-id")
        self.assertIn("InvalidParameterException", response["Reason"])
        self.assertNotIn("secret-password-token", response["Reason"])
        self.assertTrue(response["NoEcho"])

    def test_success_response_never_contains_the_password(self):
        responses = []
        with patch.object(admin, "client", return_value=Cognito()), patch.object(
                admin, "put", side_effect=lambda *args: responses.append(args)):
            result = admin.lambda_handler(event(), None)
        self.assertEqual(result, {"Status": "SUCCESS"})
        self.assertEqual(responses[0][0], "https://response.example.test/private")
        self.assertNotIn(FIXTURE_ADMIN_PW.encode(), responses[0][1])
        self.assertEqual(json.loads(responses[0][1])["PhysicalResourceId"],
                         "ap-northeast-2_Example/bootstrap-admin")

    def test_response_and_unexpected_errors_do_not_echo_secret_urls(self):
        with patch.object(admin, "_open_https", side_effect=RuntimeError(
                "https://s3.example.test/?token=never-log-this")):
            with self.assertRaises(admin.BootstrapError) as caught:
                admin.put("https://s3.example.test/?token=never-log-this", b"private-body", {})
        self.assertNotIn("never-log-this", str(caught.exception))
        self.assertNotIn("private-body", str(caught.exception))
        self.assertNotIn("never-log-this", admin.safe_reason(ValueError("never-log-this")))


class ResourceTests(unittest.TestCase):
    original = {
        "Parameters": {"MfaMode": {"Type": "String", "Default": "OFF"}},
        "Resources": {
            "UserPool": {"Type": "AWS::Cognito::UserPool", "Properties": {
                "UsernameAttributes": ["email"], "MfaConfiguration": "OFF",
                "Policies": {"PasswordPolicy": {
                    "MinimumLength": 12, "RequireLowercase": True, "RequireUppercase": True,
                    "RequireNumbers": True, "RequireSymbols": True, "TemporaryPasswordValidityDays": 3}},
            }},
            "UserPoolClient": {"Type": "AWS::Cognito::UserPoolClient", "Properties": {
                "ExplicitAuthFlows": ["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
                "AllowedOAuthFlows": ["code"],
            }},
        },
    }

    @classmethod
    def setUpClass(cls):
        cls.source = copy.deepcopy(cls.original)
        cls.template = resource_helper.resources(copy.deepcopy(cls.original))

    def test_only_fresh_template_gets_username_pool_and_required_email(self):
        self.assertEqual(self.source, self.original)
        self.assertNotIn("Default", self.template["Parameters"]["AdminEmail"])
        pool = self.template["Resources"]["UserPool"]
        self.assertNotIn("UsernameAttributes", pool["Properties"])
        self.assertEqual(pool["DeletionPolicy"], "Retain")
        policy = pool["Properties"]["Policies"]["PasswordPolicy"]
        self.assertEqual(policy["MinimumLength"], 12)
        self.assertTrue(all(policy[key] for key in (
            "RequireLowercase", "RequireUppercase", "RequireNumbers", "RequireSymbols")))
        self.assertEqual(policy["TemporaryPasswordValidityDays"], 30)

    def test_sign_in_client_is_unchanged(self):
        client = self.template["Resources"]["UserPoolClient"]["Properties"]
        self.assertEqual(client, self.original["Resources"]["UserPoolClient"]["Properties"])

    def test_password_is_required_hidden_and_satisfies_the_pool_policy(self):
        parameter = self.template["Parameters"]["AdminPassword"]
        self.assertIs(parameter["NoEcho"], True)
        self.assertNotIn("Default", parameter)
        pattern = parameter["AllowedPattern"]
        self.assertEqual(parameter["MinLength"], 12)
        self.assertIsNotNone(re.fullmatch(pattern, "WorkshopTemp123!"))
        for weak in ("admin", "adminadmin123!", "ADMINADMIN123!", "AdminAdminAdmin!",
                     "AdminAdmin1234", "Admin Admin123!"):
            self.assertIsNone(re.fullmatch(pattern, weak), weak)
        self.assertNotIn("AdminPassword", json.dumps(self.template["Outputs"]))

    def test_provider_gets_password_by_reference_and_minimal_permissions(self):
        resources = self.template["Resources"]
        bootstrap = resources["BootstrapAdmin"]["Properties"]
        self.assertEqual(bootstrap["InitialPassword"], {"Ref": "AdminPassword"})
        self.assertEqual(bootstrap["AdminEmail"], {"Ref": "AdminEmail"})
        self.assertEqual(len(bootstrap["Groups"]), 3)
        statements = resources["AdminBootstrapRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        actions = {action for statement in statements for action in (
            statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]])}
        self.assertEqual({action for action in actions if action.startswith("cognito-idp:")}, {
            "cognito-idp:AdminGetUser", "cognito-idp:AdminListGroupsForUser",
            "cognito-idp:AdminCreateUser", "cognito-idp:AdminAddUserToGroup"})
        self.assertFalse(any(action.startswith("iam:") for action in actions))
        self.assertEqual(statements[0]["Resource"], {"Fn::GetAtt": ["UserPool", "Arn"]})
        function = resources["AdminBootstrapFunction"]["Properties"]
        self.assertNotIn("Environment", function)
        self.assertEqual(function["Code"]["ZipFile"], (HERE / "bootstrap-admin.py").read_text())
        self.assertNotIn("AdminImportLogsRole", resources)


if __name__ == "__main__":
    unittest.main()
