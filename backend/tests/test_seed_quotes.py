import uuid
from unittest.mock import AsyncMock, Mock

from app.models.customer import Customer
from app.models.user import User
from app.schemas.quote import AutoDetailsCreate
from app.services.rating import AutoRatingInput, rate_quote
from scripts.seed_expanded import QUOTE_TAGS, _ensure_quotes


async def test_seed_quotes_have_valid_details_and_pricing() -> None:
    db = Mock(scalar=AsyncMock(return_value=None))
    await _ensure_quotes(db, Customer(id=uuid.uuid4()), User(id=uuid.uuid4()))
    quotes = [call.args[0] for call in db.add.call_args_list]
    assert {q.status: q.notes for q in quotes} == QUOTE_TAGS
    for quote in quotes:
        inputs = AutoRatingInput.model_validate(quote.rating_inputs)
        details = AutoDetailsCreate.model_validate(quote.policy_details)
        assert inputs.vehicle_year == details.year
        result = rate_quote(quote.policy_type, inputs)
        assert quote.quoted_premium == result.annual_premium
        assert quote.monthly_premium == result.monthly_premium
        assert quote.risk_tier == result.risk_tier
        assert quote.rating_factors == [f.model_dump(mode="json") for f in result.factors]
