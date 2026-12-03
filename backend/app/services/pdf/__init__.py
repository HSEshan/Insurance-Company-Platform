"""Deterministic PDF rendering for carrier-issued documents.

Pure and I/O-free by design: renderers take plain dataclasses and return bytes.
Storing the result is the caller's job (see ``services/pdf_service.py``).
"""

from app.services.pdf.content import (
    DecisionLetterData,
    DeclarationData,
    PartyDetails,
    ReceiptData,
)
from app.services.pdf.decision_letter import render_claim_decision_letter
from app.services.pdf.declaration import render_policy_declaration
from app.services.pdf.receipt import render_payment_receipt

__all__ = [
    "DeclarationData",
    "DecisionLetterData",
    "PartyDetails",
    "ReceiptData",
    "render_claim_decision_letter",
    "render_payment_receipt",
    "render_policy_declaration",
]
