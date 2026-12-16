from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from db_asyncpg.ports.clients import ActiveClientWallet
from db_asyncpg.ports.ledger import WalletAccountSnapshot
from domain import CurrencyCode, DomainStateError, DomainValidationError
from services.capital.transfer_models import (
    CapitalTransferCommand,
    CapitalTransferKind,
    CapitalTransferPreview,
)


@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "Infinity", "1e30", "0.000000001"])
def test_capital_transfer_rejects_invalid_amount(amount: str) -> None:
    with pytest.raises(DomainValidationError, match="Сумма"):
        CapitalTransferCommand(
            owner_id=1, kind=CapitalTransferKind.DEPOSIT, currency=CurrencyCode("RUB"),
            amount=Decimal(amount), move_at=date(2026, 8, 26),
        )


@pytest.mark.parametrize(
    ("currency", "rate"), [("RUB", "1"), ("USDT", None), ("USDT", "0"), ("USDT", "NaN"), ("EUR", None)],
)
def test_capital_transfer_checks_currency_and_manual_rate(currency: str, rate: str | None) -> None:
    with pytest.raises(DomainValidationError):
        CapitalTransferCommand(
            owner_id=1, kind=CapitalTransferKind.WITHDRAWAL, currency=CurrencyCode(currency),
            amount=Decimal(10), move_at=date(2026, 8, 26),
            manual_rub_rate=Decimal(rate) if rate is not None else None,
        )


def test_only_usdt_deposit_has_rounded_rub_valuation() -> None:
    for kind, expected in (
        (CapitalTransferKind.DEPOSIT, Decimal("85.01")), (CapitalTransferKind.WITHDRAWAL, None),
    ):
        command = CapitalTransferCommand(
            owner_id=1, kind=kind, currency=CurrencyCode("USDT"),
            amount=Decimal(1), move_at=date(2026, 8, 26), manual_rub_rate=Decimal("85.005"),
        )
        assert command.rub_valuation == expected


@pytest.mark.parametrize("kind", [CapitalTransferKind.DEPOSIT, CapitalTransferKind.WITHDRAWAL])
def test_capital_transfer_validates_source_balance_and_wallet_precision(kind: CapitalTransferKind) -> None:
    def preview(amount: str, wallet: str, capital: str) -> CapitalTransferPreview:
        return CapitalTransferPreview(
            id=uuid4(), actor_id=115, wallet_binding_version=1,
            command=CapitalTransferCommand(
                owner_id=1, kind=kind, currency=CurrencyCode("RUB"),
                amount=Decimal(amount), move_at=date(2026, 8, 26),
            ),
            wallet=ActiveClientWallet(1, -7001, "Test wallet"),
            account=WalletAccountSnapshot(1, 2, Decimal(wallet)),
            capital_before=Decimal(capital), expires_at=datetime(2026, 8, 26, tzinfo=UTC),
        )

    with pytest.raises(DomainValidationError, match="точности счёта"):
        preview("1.001", "100", "100").validate_balances()
    with pytest.raises(DomainStateError, match="Остаток не соответствует"):
        preview("1", "100.001", "100").validate_balances()
    with pytest.raises(DomainStateError, match="Недостаточно средств"):
        preview("101", "100", "100").validate_balances()
