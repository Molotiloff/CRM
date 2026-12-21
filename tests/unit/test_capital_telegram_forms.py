from datetime import date
from decimal import Decimal

import pytest

from domain import CurrencyCode, DomainValidationError
from services.capital.transfer_models import CapitalTransferKind
from telegram_adapters import capital_forms as forms


@pytest.mark.parametrize("input_text", [
    "1 | USDT | NaN | 2024-02-17 | 90 | -",
    "1 | USDT | 10 | 2024-02-17 | - | -",
    "1 | RUB | 10 | 2024-02-17 | 90 | -",
    "1 | RUB | 10 | 2024-02-30 | - | -",
    "0 | RUB | 10 | 2024-02-17 | - | -",
    "1к | RUB | 10 | 2024-02-17 | - | -",
    "1 | USDT | 10 | 2024-02-17 | 90к | -",
])
def test_invalid_transfer_inputs_never_yield_a_command(input_text: str) -> None:
    with pytest.raises(DomainValidationError):
        forms.transfer(input_text, CapitalTransferKind.DEPOSIT, direct_fact=False)


def test_transfer_keeps_currency_precision_and_external_fact_reference() -> None:
    transfer, reference = forms.transfer(
        "1 | USDT | 10,001 | 2024-02-17 | 90,01 | - | synthetic:receipt",
        CapitalTransferKind.DEPOSIT,
        direct_fact=True,
    )
    assert transfer.amount == Decimal("10.001")
    assert transfer.manual_rub_rate == Decimal("90.01")
    assert transfer.comment is None
    assert reference == "synthetic:receipt"


def test_money_fields_in_capital_forms_accept_shorthand() -> None:
    transfer, _ = forms.transfer(
        "1 | RUB | 11кк | 2024-02-17 | - | -", CapitalTransferKind.DEPOSIT, direct_fact=False,
    )
    assert transfer.amount == Decimal("11000000")
    fact = forms.manual_fact("приход | RUB | 1,5кк | 2024-02-17 | 42 | квитанция 1кк")
    assert fact.terms.amount == Decimal("1500000")
    assert fact.evidence == "квитанция 1кк"
    fixed = forms.fixed_interest("1 | 2024-02 | RUB | - | 2кк")
    assert fixed.approved_amount == Decimal("2000000")
    split = forms.split("2024-02 | 1кк | RUB | 2кк | Отчёт")
    assert split.amount == Decimal("1000000")
    assert split.report is not None and split.report.amount == Decimal("2000000")
    assert forms.correction("17 | -1к | Сверка").amount_delta == Decimal("-1000")


def test_cancel_requires_explicit_answers_about_the_issuance_and_payment() -> None:
    with pytest.raises(DomainValidationError, match="да.*нет"):
        forms.cancel("00000000-0000-0000-0000-000000000001 | да | - | Проверено")
    command = forms.cancel("00000000-0000-0000-0000-000000000001 | да | нет | Нужна сверка")
    assert command.no_issuance_confirmed is True
    assert command.no_payment_in_progress_confirmed is False


def test_interest_terms_use_monthly_percent_and_two_currencies() -> None:
    command = forms.interest_settings(6, "2,5% | 2027-01-01 | rub | USDT")
    assert command.owner_id == 6
    assert command.monthly_percent == Decimal("2.5")
    assert command.effective_from == date(2027, 1, 1)
    assert command.principal_currency == CurrencyCode("RUB")
    assert command.payout_currency == CurrencyCode("USDT")


@pytest.mark.parametrize(("owner_id", "text"), [
    (0, "2.5 | 2027-01-01 | RUB | RUB"),
    (6, "-2.5 | 2027-01-01 | RUB | RUB"),
    (6, "NaN | 2027-01-01 | RUB | RUB"),
    (6, "0.0000000000001 | 2027-01-01 | RUB | RUB"),
    (6, "99999999999999999999999999.9999999999999 | 2027-01-01 | RUB | RUB"),
    (6, "2.5 | 2027-02-29 | RUB | RUB"),
    (6, "2.5 | 2027-01-01 | EUR | RUB"),
    (6, "2.5 | 2027-01-01 | RUB | USD"),
])
def test_invalid_interest_terms_are_rejected(owner_id: int, text: str) -> None:
    with pytest.raises(DomainValidationError):
        forms.interest_settings(owner_id, text)
