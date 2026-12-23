"""The verified-email header is trusted only behind the shared secret and strictly validated."""
import sys
sys.dont_write_bytecode = True
from email.message import Message
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.federation import Federation  # noqa: E402

SECRET = "s" * 48


def make():
    fed = object.__new__(Federation)  # the 0600/uid secret-file check is POSIX only
    fed._secret = SECRET.encode()
    return fed


def headers(*extra, secret=SECRET):
    message = Message()
    for key, value in (("X-DBOps-Federation-Secret", secret), ("X-DBOps-User", "sub-1"), ("X-DBOps-Role", "admin"),
                       ("X-DBOps-Session", "a" * 64)) + extra:
        message[key] = value
    return message


class VerifiedEmail(unittest.TestCase):
    def test_absent_header_means_no_verified_email(self):
        user = make().session(headers(), ("127.0.0.1", 1))["user"]
        self.assertEqual(user, {"name": "sub-1", "role": "admin"})

    def test_valid_header_is_normalised(self):
        user = make().session(headers(("X-DBOps-Verified-Email", "Me@Example.com")), ("127.0.0.1", 1))["user"]
        self.assertEqual(user["verified_email"], "me@example.com")

    def test_malformed_or_duplicate_is_refused(self):
        for extra in ((("X-DBOps-Verified-Email", "not-an-email"),),
                      (("X-DBOps-Verified-Email", "a@example.com"), ("X-DBOps-Verified-Email", "b@example.com"))):
            with self.subTest(extra=extra), self.assertRaises(ConsoleError):
                make().session(headers(*extra), ("127.0.0.1", 1))

    def test_wrong_secret_refuses_before_email(self):
        with self.assertRaises(ConsoleError):
            make().session(headers(("X-DBOps-Verified-Email", "a@example.com"), secret="w" * 48), ("127.0.0.1", 1))


if __name__ == "__main__":
    unittest.main()
