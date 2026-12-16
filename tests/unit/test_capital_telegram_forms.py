from decimal import Decimal

import pytest

from domain import DomainValidationError
from services.capital.transfer_models import CapitalTransferKind
from telegram_adapters import capital_forms as forms


@pytest.mark.parametrize("input_text", [
    "1 | USDT | NaN | 2024-02-17 | 90 | -",
    "1 | USDT | 10 | 2024-02-17 | - | -",
    "1 | RUB | 10 | 2024-02-17 | 90 | -",
    "1 | RUB | 10 | 2024-02-30 | - | -",
    "0 | RUB | 10 | 2024-02-17 | - | -",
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


def test_cancel_requires_explicit_answers_about_the_issuance_and_payment() -> None:
    with pytest.raises(DomainValidationError, match="да.*нет"):
        forms.cancel("00000000-0000-0000-0000-000000000001 | да | - | Проверено")
    command = forms.cancel("00000000-0000-0000-0000-000000000001 | да | нет | Нужна сверка")
    assert command.no_issuance_confirmed is True
    assert command.no_payment_in_progress_confirmed is False
