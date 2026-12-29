"""A token nobody signed is refused, however it is malformed.

PyJWT before 2.15 let a deeply nested header or payload out as ``RecursionError``,
which no ``except jwt.PyJWTError`` catches: a 500 for anyone who sends one.
"""

import base64
import json

import jwt
import pytest

from app.core.security import create_access_token, decode_token


def _part(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


NESTED = "[" * 200_000 + "]" * 200_000
HEADER = _part(json.dumps({"alg": "HS256", "typ": "JWT"}))


@pytest.mark.parametrize(
    "token",
    [
        f"{_part(NESTED)}.{_part('{}')}.x",
        f"{HEADER}.{_part(NESTED)}.x",
        "a.b.c",
        "",
        "\ufeff.x.y",
    ],
    ids=["nested header", "nested payload", "garbage", "empty", "byte order mark"],
)
def test_malformed_token_is_an_ordinary_refusal(token):
    with pytest.raises(jwt.PyJWTError):
        decode_token(token)


def test_a_real_token_still_works():
    assert decode_token(create_access_token("someone"))["sub"] == "someone"
