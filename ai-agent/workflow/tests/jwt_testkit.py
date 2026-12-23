"""
시험용 RSA 키·JWT 만들기 (외부 라이브러리 없음). 시험에서만 쓴다: 소수 생성은 Miller-Rabin, 서명은 교과서 RSA + PKCS#1 v1.5 패딩.
"""

import base64
import hashlib
import json
import random

_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _is_probable_prime(n: int, rng: random.Random, rounds: int = 32) -> bool:
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        x = pow(rng.randrange(2, n - 1), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int, rng: random.Random) -> int:
    while True:
        c = rng.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _is_probable_prime(c, rng):
            return c


class RsaKey:
    def __init__(self, seed: int, bits: int = 2048):
        rng = random.Random(seed)
        e = 65537
        while True:
            p, q = _prime(bits // 2, rng), _prime(bits // 2, rng)
            phi = (p - 1) * (q - 1)
            if p != q and phi % e and (p * q).bit_length() == bits:
                break
        self.n, self.e, self.d = p * q, e, pow(e, -1, phi)

    def sign(self, message: bytes) -> bytes:
        k = (self.n.bit_length() + 7) // 8
        t = _SHA256_PREFIX + hashlib.sha256(message).digest()
        em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
        return pow(int.from_bytes(em, "big"), self.d, self.n).to_bytes(k, "big")

    def jwk(self, kid: str) -> dict:
        def b(i: int) -> str:
            return b64(i.to_bytes((i.bit_length() + 7) // 8, "big"))
        return {"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig", "n": b(self.n), "e": b(self.e)}


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_jwt(key: RsaKey, claims: dict, kid: str = "k1", alg: str = "RS256") -> str:
    head = b64(json.dumps({"kid": kid, "alg": alg}).encode())
    body = b64(json.dumps(claims).encode())
    sig = b64(key.sign(f"{head}.{body}".encode()))
    return f"{head}.{body}.{sig}"
