from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from domain import CurrencyCode, DomainValidationError
from services.capital.direct_models import CapitalFactTerms, ManualCapitalFact, RecordedFactRef
from services.capital.transfer_models import CapitalTransferKind


@pytest.mark.parametrize(
    ("currency", "reference", "verified"),
    [("RUB", "", True), ("RUB", "cash_vault:14", True), ("RUB", "doc-14", False), ("USDT", "doc-14", True)],
)
def test_manual_fact_requires_verified_external_identity(currency: str, reference: str, verified: bool) -> None:
    fact = ManualCapitalFact(
        reference=reference, evidence="Verified receipt", external_unposted_confirmed=verified,
        terms=CapitalFactTerms(CapitalTransferKind.DEPOSIT, CurrencyCode(currency), Decimal(10), date(2026, 8, 26)),
    )
    with pytest.raises(DomainValidationError):
        fact.observation()


def test_usdt_hash_has_one_case_independent_identifier() -> None:
    fact = ManualCapitalFact(
        reference="  " + "A1" * 32, evidence="Verified receipt", external_unposted_confirmed=True,
        terms=CapitalFactTerms(CapitalTransferKind.WITHDRAWAL, CurrencyCode("USDT"), Decimal(10), date(2026, 8, 26)),
    )
    assert fact.observation().source_ref == "usdt_tx:" + "a1" * 32


def test_vault_transactions_are_not_recorded_fact_sources() -> None:
    with pytest.raises(DomainValidationError):
        RecordedFactRef("cash_vault", 1)
