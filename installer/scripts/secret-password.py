#!/usr/bin/env python3
"""Extract a password from a plain SecretString or a JSON password secret."""
import json
import sys


def password(raw):
    try:
        value = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(value, dict):
        result = value.get("password")
        if not isinstance(result, str) or not result:
            raise ValueError("JSON SecretString에 비어 있지 않은 문자열 password 필드가 필요합니다.")
        return result
    # Non-object JSON can itself be a literal password, e.g. 'true' or '1234'.
    return raw


if __name__ == "__main__":
    try:
        sys.stdout.write(password(sys.stdin.read().removesuffix("\n")))
    except ValueError as error:
        raise SystemExit(str(error)) from None
