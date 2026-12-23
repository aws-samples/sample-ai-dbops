"""Add default-admin provisioning to a NEW quick-create template only.

The deployed email-sign-in pool cannot change its sign-in attributes in place.
This helper is deliberately separate from render-template.py and mutates only
the template explicitly passed by the fresh-install renderer.
"""
import hashlib
from pathlib import Path


HERE = Path(__file__).resolve().parent
TEMPORARY_PASSWORD_DAYS = 30


def resources(template):
    parameters = template.setdefault("Parameters", {})
    parameters["AdminEmail"] = {
        "Type": "String",
        "MinLength": 3,
        "MaxLength": 320,
        "AllowedPattern": r"^[^@\s,\\\"]+@[^@\s,\\\"]+\.[^@\s,\\\"]+$",
        "ConstraintDescription": "Enter the administrator's valid email address.",
        "Description": "Email owned by the administrator, used for account recovery. Required; no default.",
    }
    parameters["AdminPassword"] = {
        "Type": "String", "NoEcho": True,
        "MinLength": 12, "MaxLength": 99,
        "AllowedPattern": r"^(?=.*[a-z])(?=.*[A-Z])(?=.*[0-9])(?=.*[^A-Za-z0-9\s])\S+$",
        "ConstraintDescription": "Use 12-99 characters with upper case, lower case, a number and a symbol; no spaces.",
        "Description": "Temporary password of the initial 'admin' user; Cognito requires a new password at first sign-in. "
                       "Used only when the stack is created.",
    }
    parameters.setdefault("ApproverGroup", {
        "Type": "String", "Default": "dbops-approver", "AllowedPattern": "^[A-Za-z0-9_-]{1,128}$",
    })
    if "MfaMode" in parameters:
        parameters["MfaMode"] = {
            "Type": "String", "Default": "OFF", "AllowedValues": ["OFF"],
            "Description": "Fresh default-admin setup uses username/password sign-in.",
        }
    items = template["Resources"]
    pool = items["UserPool"]
    pool["DeletionPolicy"] = "Retain"
    pool["UpdateReplacePolicy"] = "Retain"
    pool_properties = pool["Properties"]
    pool_properties.pop("UsernameAttributes", None)
    pool_properties.pop("AliasAttributes", None)
    pool_properties["AutoVerifiedAttributes"] = ["email"]
    pool_properties["MfaConfiguration"] = {"Ref": "MfaMode"} if "MfaMode" in parameters else "OFF"
    pool_properties.pop("EnabledMfas", None)
    template.get("Conditions", {}).pop("MfaEnabled", None)
    # Keep the ordinary 12-character policy. Only the unused-temporary-password
    # window is longer, so a stack prepared ahead of a workshop stays usable.
    pool_properties.setdefault("Policies", {}).setdefault("PasswordPolicy", {})[
        "TemporaryPasswordValidityDays"] = TEMPORARY_PASSWORD_DAYS
    for logical, name in (
        ("ApproverUserGroup", {"Ref": "ApproverGroup"}),
        ("InstallerUserGroup", "dbops-installers"),
        ("CentralAdminGroup", "dbops-central-admin"),
    ):
        items.setdefault(logical, {
            "Type": "AWS::Cognito::UserPoolGroup",
            "Properties": {"UserPoolId": {"Ref": "UserPool"}, "GroupName": name},
        })
    items["AdminBootstrapRole"] = {
        "Type": "AWS::IAM::Role",
        "Properties": {
            "AssumeRolePolicyDocument": {
                "Version": "2012-10-17", "Statement": [{
                    "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }],
            },
            "Policies": [{
                "PolicyName": "BootstrapOnlyThisUserPool",
                "PolicyDocument": {"Version": "2012-10-17", "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": [
                            "cognito-idp:AdminGetUser", "cognito-idp:AdminListGroupsForUser",
                            "cognito-idp:AdminCreateUser", "cognito-idp:AdminAddUserToGroup",
                        ],
                        "Resource": {"Fn::GetAtt": ["UserPool", "Arn"]},
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                        "Resource": {"Fn::Sub": "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/lambda/${EnvName}-bootstrap-admin:*"},
                    },
                ]},
            }],
        },
    }
    source = (HERE / "bootstrap-admin.py").read_text()
    items["AdminBootstrapFunction"] = {
        "Type": "AWS::Lambda::Function",
        "Properties": {
            "FunctionName": {"Fn::Sub": "${EnvName}-bootstrap-admin"},
            "Runtime": "python3.12", "Handler": "index.lambda_handler",
            "Role": {"Fn::GetAtt": ["AdminBootstrapRole", "Arn"]},
            "Timeout": 120, "MemorySize": 256,
            "Code": {"ZipFile": source},
        },
    }
    items["BootstrapAdmin"] = {
        "Type": "Custom::DefaultCognitoAdmin",
        "DependsOn": ["ApproverUserGroup", "InstallerUserGroup", "CentralAdminGroup"],
        "Properties": {
            "ServiceToken": {"Fn::GetAtt": ["AdminBootstrapFunction", "Arn"]},
            "ServiceTimeout": "300",
            "UserPoolId": {"Ref": "UserPool"},
            "AdminEmail": {"Ref": "AdminEmail"},
            "InitialPassword": {"Ref": "AdminPassword"},
            "Groups": [{"Ref": "ApproverGroup"}, "dbops-installers", "dbops-central-admin"],
            "ScriptSha256": hashlib.sha256(source.encode()).hexdigest(),
        },
    }
    outputs = template.setdefault("Outputs", {})
    outputs["InitialAdminUsername"] = {
        "Description": "Default administrator created only during the initial installation.",
        "Value": "admin",
    }
    outputs["AdminRecoveryEmail"] = {
        "Description": "Administrator-provided account recovery email.",
        "Value": {"Ref": "AdminEmail"},
    }
    contexts = {
        "UserPool": (
            "A fresh quick-create installation needs literal username sign-in for the requested default administrator.",
            ["Never apply this sign-in-schema change to an existing email-sign-in pool",
             "Retain the pool and users when the stack or resource is removed",
             "Keep the ordinary 12-character password policy and self-signup restriction",
             "Keep email auto-verification for account recovery; initial bootstrap requires MFA OFF",
             "Only the temporary-password validity window differs from the existing-infrastructure pool"],
        ),
        "ApproverUserGroup": (
            "The fresh administrator can approve AI actions through the existing Cognito JWT contract.",
            ["Keep this group synchronized with the workflow's required approver group",
             "Do not restore removed membership during a stack update"],
        ),
        "InstallerUserGroup": (
            "The fresh administrator can open authorized installation operations.",
            ["Do not restore removed membership during a stack update"],
        ),
        "CentralAdminGroup": (
            "The fresh administrator can configure central management.",
            ["Do not restore removed membership during a stack update"],
        ),
        "AdminBootstrapRole": (
            "Provision one initial user in this stack's user pool without granting the web host identity-management rights.",
            ["Limit Cognito operations to this pool",
             "Do not grant password-reset, user-delete, or unrestricted identity-management permissions"],
        ),
        "AdminBootstrapFunction": (
            "Create the default administrator with a policy-compliant temporary password.",
            ["Create one user only during Create; Cognito forces a new password at first sign-in",
             "Never log passwords, tokens, events, or presigned URLs",
             "Use only the Lambda runtime SDK; no code is downloaded"],
        ),
        "BootstrapAdmin": (
            "Make successful administrator provisioning part of the fresh CloudFormation installation result.",
            ["Updates and deletes must preserve user credentials and current group membership",
             "Existing users must be usable with the expected groups before a retried Create can succeed",
             "Require a customer-supplied recovery email and never output the initial password",
             "Changing AdminPassword after creation must not reset the user's password"],
        ),
    }
    for logical, (why, must) in contexts.items():
        items[logical].setdefault("Metadata", {})["com.aws.cloudformation.Context"] = {
            "why": why, "must": must,
        }
    return template
