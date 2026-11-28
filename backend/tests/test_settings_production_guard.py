"""The production settings guard refuses public dev defaults."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

SAFE = {
    "SECRET_KEY": "a" * 64,
    "ENCRYPTION_KEY": "b" * 44,
    "MINIO_ACCESS_KEY": "app-user-123",
    "MINIO_SECRET_KEY": "c" * 40,
}


def make(**overrides: str) -> Settings:
    return Settings(_env_file=None, **{**SAFE, **overrides})


def test_production_with_safe_values_starts() -> None:
    assert make(APP_ENV="production").APP_ENV == "production"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("SECRET_KEY", "CHANGE_ME_IN_PRODUCTION_use_a_256_bit_random_hex_value"),
        ("ENCRYPTION_KEY", "dev-only-insecure-32byte-key-padding-000000="),
        ("MINIO_ACCESS_KEY", "minioadmin"),
        ("MINIO_SECRET_KEY", "minioadmin"),
        ("MINIO_ACCESS_KEY", "CHANGE_ME_MINIO_USER"),
    ],
)
def test_production_rejects_default(field: str, value: str) -> None:
    with pytest.raises(ValidationError, match=field):
        make(APP_ENV="production", **{field: value})


def test_development_allows_defaults() -> None:
    s = Settings(_env_file=None, APP_ENV="development")
    assert s.MINIO_ACCESS_KEY == "minioadmin"


def test_otp_codes_not_exposed_by_default() -> None:
    assert Settings(_env_file=None).OTP_EXPOSE_SIMULATED_CODES is False
