"""CloudFormation provider that creates the initial `admin` console user.

Only a fresh Create makes a user, with a temporary password that Cognito forces
the administrator to replace at first sign-in. Updates preserve the user's
password and group membership; Delete retains the user.
Never log the event, the password, or the CloudFormation response URL.
"""
import json
import os
import re
import urllib.parse
import urllib.request

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


USERNAME = "admin"
READY_STATES = {"CONFIRMED", "FORCE_CHANGE_PASSWORD"}


class BootstrapError(RuntimeError):
    """A deliberately non-secret message suitable for CloudFormation events."""


def _https_opener():
    """An opener that only speaks HTTPS (plus the error/redirect/proxy processing urlopen applies)."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.HTTPSHandler()):
        opener.add_handler(handler)
    return opener


def _open_https(request, timeout):
    """urlopen(request, timeout=...) restricted to https:// URLs."""
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Only https URLs are allowed")
    return _https_opener().open(request, timeout=timeout)


def put(url, body, headers):
    request = urllib.request.Request(url, data=body, headers=headers, method="PUT")
    try:
        with _open_https(request, timeout=20) as response:
            if not 200 <= response.status < 300:
                raise BootstrapError("The CloudFormation response was not accepted.")
    except BootstrapError:
        raise
    except Exception:
        # urllib exceptions can contain the complete presigned URL.
        raise BootstrapError("The CloudFormation response failed; no URL or payload was logged.") from None


def client():
    return boto3.Session(region_name=os.environ["AWS_REGION"]).client(
        "cognito-idp",
        config=Config(connect_timeout=5, read_timeout=15,
                      retries={"mode": "standard", "total_max_attempts": 3}),
    )


def existing_user(cognito, pool):
    try:
        return cognito.admin_get_user(UserPoolId=pool, Username=USERNAME)
    except cognito.exceptions.UserNotFoundException:
        return None


def bootstrap(event, context=None, *, cognito=None):
    properties = event.get("ResourceProperties", {})
    pool = properties.get("UserPoolId", "")
    result = {"Username": USERNAME, "UserPoolId": pool, "Created": False}
    request_type = event.get("RequestType")
    # Updates must not recreate a deliberately removed user, reset a changed
    # password or restore revoked permissions. Delete never removes an account.
    if request_type in {"Update", "Delete"}:
        return {**result, "Status": "Preserved"}
    if request_type != "Create":
        raise BootstrapError("Unsupported CloudFormation request type.")
    email = properties.get("AdminEmail", "")
    if not isinstance(email, str) or not re.fullmatch(r"[^@\s,\\\"]+@[^@\s,\\\"]+\.[^@\s,\\\"]+", email):
        raise BootstrapError("AdminEmail must be the administrator's valid email address.")
    password = properties.get("InitialPassword", "")
    if not isinstance(password, str) or not password:
        raise BootstrapError("AdminPassword is required.")
    groups = properties.get("Groups", [])
    if not isinstance(groups, list) or len(groups) != 3 or not all(
            isinstance(group, str) and re.fullmatch(r"[\w-]{1,128}", group) for group in groups):
        raise BootstrapError("Exactly three valid administrator groups are required.")
    if len(set(groups)) != 3:
        raise BootstrapError("Administrator groups must be distinct.")
    if not isinstance(pool, str) or not re.fullmatch(r"[\w-]+_[A-Za-z0-9]+", pool):
        raise BootstrapError("A valid Cognito user pool ID is required.")
    cognito = cognito or client()
    existing = existing_user(cognito, pool)
    if existing is not None:
        pages = cognito.get_paginator("admin_list_groups_for_user").paginate(
            UserPoolId=pool, Username=USERNAME)
        current_groups = {group["GroupName"] for page in pages for group in page.get("Groups", [])}
        if existing.get("UserStatus") not in READY_STATES or not set(groups).issubset(current_groups):
            raise BootstrapError(
                "Existing admin setup is incomplete; no password or group membership was changed. "
                "Inspect the earlier bootstrap failure before retrying.")
        return {**result, "Status": "Existing user preserved"}
    try:
        cognito.admin_create_user(
            UserPoolId=pool, Username=USERNAME, TemporaryPassword=password,
            # The password is delivered by the deployer, not by Cognito email.
            MessageAction="SUPPRESS",
            UserAttributes=[{"Name": "email", "Value": email},
                            {"Name": "email_verified", "Value": "true"}],
        )
    except cognito.exceptions.InvalidPasswordException:
        raise BootstrapError(
            "AdminPassword does not satisfy the user pool password policy "
            "(12+ characters with upper case, lower case, number and symbol).") from None
    for group in groups:
        cognito.admin_add_user_to_group(UserPoolId=pool, Username=USERNAME, GroupName=group)
    return {**result, "Created": True, "Status": "Ready"}


def safe_reason(error):
    if isinstance(error, BootstrapError):
        return str(error)
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code", "Unknown")
        operation = getattr(error, "operation_name", "Cognito")
        safe = lambda value: re.sub(r"[^A-Za-z0-9_]", "", str(value))[:80]
        return f"{safe(operation)} failed ({safe(code)}). Provider inputs and service details were not logged."
    return f"Admin bootstrap failed ({type(error).__name__}); sensitive details were not logged."


def lambda_handler(event, context):
    status, data, reason = "SUCCESS", {}, "Admin bootstrap completed."
    try:
        data = bootstrap(event, context)
    except Exception as error:
        status, reason = "FAILED", safe_reason(error)
    pool = event.get("ResourceProperties", {}).get("UserPoolId", "unknown")
    response = {
        "Status": status, "Reason": reason,
        "PhysicalResourceId": event.get("PhysicalResourceId") or f"{pool}/bootstrap-admin",
        "StackId": event["StackId"], "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"], "NoEcho": True, "Data": data,
    }
    put(event["ResponseURL"], json.dumps(response).encode(), {"content-type": ""})
    return {"Status": status}
