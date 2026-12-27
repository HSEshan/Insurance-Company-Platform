"""The landing page prints this quote (frontend/src/features/landing/LandingPage.tsx).

If a rate changes and this fails, update the example there too.
"""

from decimal import Decimal

from app.services.rating.engine import rate_auto
from app.services.rating.inputs import AutoRatingInput


def test_landing_example_matches_the_engine():
    result = rate_auto(
        AutoRatingInput(
            state="CO",
            driver_age=34,
            vehicle_type="suv",
            vehicle_year=2023,
            credit_score=760,
            speeding_violations=1,
            has_existing_home_policy=True,
        )
    )
    assert result.base_premium == Decimal("900.00")
    assert {f.name: f.multiplier for f in result.factors if f.multiplier != 1} == {
        "vehicle_type": 1.1,
        "new_vehicle": 1.1,
        "speeding_surcharge": 1.15,
        "credit": 0.95,
        "multi_policy_discount": 0.9,
    }
    assert (result.annual_premium, result.monthly_premium) == (
        Decimal("1070.76"),
        Decimal("89.23"),
    )
