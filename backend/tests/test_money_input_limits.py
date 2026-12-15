"""Amounts and shares are refused when the column would round them."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from app.core.exceptions import AppError
from app.models.enums import UserRole
from app.schemas.claim import ClaimApprove, ClaimResolveDispute
from app.schemas.quote import LifeDetailsCreate
from app.services import claim_service, policy_service
from tests.test_claim_lifecycle import FakeSession, claim_payload, make_policy, make_user


def test_approval_that_would_store_as_zero_is_refused() -> None:
    with pytest.raises(ValidationError):
        ClaimApprove(approved_amount="0.004")
    with pytest.raises(ValidationError):
        ClaimResolveDispute(uphold_rejection=False, approved_amount="0.004")
    assert str(ClaimApprove(approved_amount="125.50").approved_amount) == "125.50"


def _life(*shares: str) -> LifeDetailsCreate:
    return LifeDetailsCreate(
        coverage_amount=100000,
        beneficiaries=[{"full_name": s, "allocation_pct": s} for s in shares],
    )


def test_shares_must_total_100_at_stored_precision() -> None:
    with pytest.raises(ValidationError):
        _life("33.333", "33.333", "33.334")
    assert len(_life("33.33", "33.33", "33.34").beneficiaries) == 3


async def test_claim_for_an_incident_after_the_term_is_refused() -> None:
    policy = make_policy(effective=date.today() - timedelta(days=370))
    policy.expiration_date = policy_service._expiration_date(policy.effective_date)
    with pytest.raises(AppError) as caught:
        await claim_service.submit_claim(
            FakeSession(policy, 0),
            make_user(UserRole.agent),
            claim_payload(policy, incident_date=policy.expiration_date + timedelta(days=1)),
        )
    assert caught.value.code == "INCIDENT_AFTER_COVERAGE"
