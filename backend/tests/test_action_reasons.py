import pytest
from pydantic import ValidationError

from app.schemas.claim import ClaimDispute, ClaimNoteCreate, ClaimReject
from app.schemas.payment import PaymentVoid
from app.schemas.policy import PolicyCancel


@pytest.mark.parametrize("schema", [ClaimReject, ClaimDispute, PolicyCancel, PaymentVoid])
def test_blank_action_reason(schema) -> None:
    with pytest.raises(ValidationError):
        schema(reason=" \t\n ")


def test_blank_action_investigation_note() -> None:
    with pytest.raises(ValidationError):
        ClaimNoteCreate(body=" \t ", note_type="investigation")
