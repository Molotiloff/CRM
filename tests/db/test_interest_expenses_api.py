from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import asyncpg
import httpx
import pytest_asyncio

from api.app import create_api_app
from api.auth import create_access_token
from api.read_repositories.dashboard import DashboardReadRepository
from api.schemas.interest_expenses import InterestExpensesResponse
from app.container import ApplicationContainer, CapitalServices
from db_asyncpg.repositories.crm_stats import CrmStatsRepo
from db_asyncpg.repositories.transactions import TransactionsRepo
from domain import CurrencyCode
from domain.user_role import UserRole
from services.capital.models import CreateCapitalOwner, PayoutKind
from services.capital.payout_models import FixedInterestCommand, ProfitSplitCommand
from services.capital.payout_posting_models import (
    FixedPayoutPosting,
    PayoutCorrectionCommand,
    ProfitDistribution,
)
from services.capital.transfer_models import CapitalTransferCommand, CapitalTransferKind
from tests.db.test_capital_payout_postings import _approve_split_settings
from tests.db.test_capital_payout_previews import (
    FEB,
    MANAGER,
    RUB,
    USDT,
    _approve_rules,
    _approve_terms,
    _bind_wallet,
    _fixed_owner,
)
from tests.fakes import FakeMessenger
from tests.unit.test_application_container import _config

_PATH = "/api/v1/expenses/interest"
_CONFIG = replace(_config(), main_dashboard_source_mode="db_only")
_USER_IDS = {role: 986_001 + index for index, role in enumerate(UserRole)}
_MARCH_END = datetime(2024, 3, 31, 18, 59, 59, tzinfo=UTC)
_APRIL_START = datetime(2024, 3, 31, 19, tzinfo=UTC)


@pytest_asyncio.fixture
async def interest_http(pool: asyncpg.Pool):
    async with pool.acquire() as con:
        await con.executemany(
            "INSERT INTO users (tg_user_id, display_name, role) VALUES ($1,'Synthetic interest reader',$2) "
            "ON CONFLICT (tg_user_id) DO UPDATE SET role=EXCLUDED.role, is_active=TRUE",
            [(user, role.value) for role, user in _USER_IDS.items()],
        )
    container = ApplicationContainer.build(_CONFIG, pool, messenger=FakeMessenger())
    app = create_api_app(_CONFIG, container=container)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://isolated.test") as http:
        yield http, container.capital


def _headers(role: UserRole) -> dict[str, str]:
    token = create_access_token(tg_user_id=_USER_IDS[role], secret=_CONFIG.crm_jwt_secret, ttl_seconds=60)
    return {"Authorization": f"Bearer {token}"}


async def test_interest_expenses_require_staff_and_validate_month(
    interest_http: tuple[httpx.AsyncClient, CapitalServices],
) -> None:
    http, _ = interest_http
    assert (await http.get(_PATH)).status_code == 401
    assert (await http.get(_PATH, headers=_headers(UserRole.cashier))).status_code == 403
    response = await http.get(_PATH, params={"month": "2024-03-01"}, headers=_headers(UserRole.accountant))
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {
        "month": "2024-03-01", "rubAmount": "0", "usdtAmount": "0", "rubTotal": "0.00",
        "unvaluedUsdtCount": 0, "entries": [],
    }
    assert (await http.get(_PATH, params={"month": "2024-03-02"}, headers=_headers(UserRole.manager))).status_code == 400
    assert (await http.post(_PATH, json={}, headers=_headers(UserRole.admin))).status_code == 405


async def _pay_fixed(
    capital: CapitalServices, owner_id: int, principal: CurrencyCode, amount: str, *, rate: Decimal | None = None,
) -> int:
    draft = await capital.fixed_interest.preview(
        MANAGER, FixedInterestCommand(owner_id, FEB, principal, rate, Decimal(amount)),
    )
    await capital.fixed_interest.approve(MANAGER, preview_id=draft.draft.id)
    first, replay = await asyncio.gather(
        capital.payout_posting.confirm(MANAGER, preview_id=draft.draft.id),
        capital.payout_posting.confirm(MANAGER, preview_id=draft.draft.id),
    )
    assert first == replay
    assert isinstance(first, FixedPayoutPosting) and first.wallet_transaction_id is not None
    return first.wallet_transaction_id


async def _correct(capital: CapitalServices, original_id: int, amount: str) -> int:
    preview = await capital.payout_corrections.preview(MANAGER, PayoutCorrectionCommand(
        original_transaction_id=original_id, amount_delta=Decimal(amount), reason="Synthetic correction",
    ))
    first, replay = await asyncio.gather(
        capital.payout_corrections.confirm(MANAGER, preview_id=preview.id),
        capital.payout_corrections.confirm(MANAGER, preview_id=preview.id),
    )
    assert first == replay and first.wallet_transaction_id is not None
    return first.wallet_transaction_id


async def _fixture_payouts(pool: asyncpg.Pool, capital: CapitalServices) -> tuple[int, int, int]:
    owner, client = await _fixed_owner(pool)
    rub_owner = await capital.owners.create(MANAGER, CreateCapitalOwner(name="Synthetic RUB", payout_kind=PayoutKind.FIXED_INTEREST))
    await _bind_wallet(pool, rub_owner.owner_id, "RUB")
    await _approve_rules(pool)
    await _approve_terms(pool, owner)
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_interest_terms (
                owner_id, principal_currency_code, effective_from, monthly_rate, rate_unit,
                payout_currency_code, approved_by_tg_user_id, approved_at
            ) VALUES ($1, 'USDT', '2024-01-01', 2, 'monthly_percent', 'USDT', 115, '2024-01-01 UTC'),
                     ($2, 'RUB', '2024-01-01', 2, 'monthly_percent', 'RUB', 115, '2024-01-01 UTC')
            """,
            owner, rub_owner.owner_id,
        )
        await con.execute(
            "INSERT INTO capital_moves (owner_id, amount, move_at) VALUES ($1, 1000, '2024-01-31'), ($2, 1000, '2024-01-31')",
            owner, rub_owner.owner_id,
        )
        await con.execute(
            """
            INSERT INTO capital_moves (
                owner_id, amount, move_at, kind, currency_code, manual_rub_rate, source_ref, idempotency_key
            ) VALUES ($1, 1000, '2024-01-31', 'deposit', 'USDT', 91, 'synthetic:interest', 'synthetic:interest')
            """,
            owner,
        )
        await con.execute(
            "INSERT INTO capital_payouts (owner_id, period, accrued, paid) VALUES ($1, '2024-03-01', 900, 800)",
            owner,
        )
        await con.execute(
            "INSERT INTO expenses (kind, category, amount, expense_at) VALUES ('fixed', '%', 777, '2024-03-31')",
        )
    ordinary = await TransactionsRepo(pool).deposit(client_id=client, currency_code="RUB", amount=Decimal(500))
    withdrawal = await capital.transfers.preview(MANAGER, CapitalTransferCommand(
        owner_id=owner, kind=CapitalTransferKind.WITHDRAWAL, currency=RUB, amount=Decimal(50), move_at=date(2024, 3, 31),
    ))
    withdrawal_result = await capital.transfers.confirm(MANAGER, preview_id=withdrawal.id)
    valued = await _pay_fixed(capital, owner, RUB, "100", rate=Decimal("90.125"))
    unvalued = await _pay_fixed(capital, owner, USDT, "5")
    rub = await _pay_fixed(capital, rub_owner.owner_id, RUB, "20")
    approved_only = await capital.fixed_interest.preview(MANAGER, FixedInterestCommand(
        owner, replace(FEB, start=date(2024, 3, 1)), RUB, Decimal(91), Decimal(500),
    ))
    await capital.fixed_interest.approve(MANAGER, preview_id=approved_only.draft.id)
    async with pool.acquire() as con:
        await con.execute(
            "UPDATE transactions SET txn_at=$2 WHERE id=ANY($1::bigint[])",
            [ordinary, withdrawal_result.posting.wallet_transaction_id, valued, unvalued, rub], _MARCH_END,
        )
    return valued, unvalued, rub


async def test_report_reads_only_posted_fixed_expenses_and_corrections_on_their_own_dates(
    pool: asyncpg.Pool, interest_http: tuple[httpx.AsyncClient, CapitalServices],
) -> None:
    http, capital = interest_http
    valued, unvalued, rub = await _fixture_payouts(pool, capital)
    valued_correction = await _correct(capital, valued, "-10")
    unvalued_correction = await _correct(capital, unvalued, "2")
    await capital.payout_corrections.preview(MANAGER, PayoutCorrectionCommand(
        original_transaction_id=valued, amount_delta=Decimal(50), reason="Synthetic unconfirmed correction",
    ))

    odd = await capital.owners.create(MANAGER, CreateCapitalOwner(name="Synthetic odd", payout_kind=PayoutKind.PROFIT_SHARE))
    even = await capital.owners.create(MANAGER, CreateCapitalOwner(name="Synthetic even", payout_kind=PayoutKind.PROFIT_SHARE))
    await _bind_wallet(pool, odd.owner_id, "RUB")
    await _approve_split_settings(pool, odd.owner_id, even.owner_id)
    split = await capital.profit_split.preview(MANAGER, ProfitSplitCommand(FEB, Decimal("20.01")))
    await capital.profit_split.approve(MANAGER, preview_id=split.draft.id)
    distribution = await capital.payout_posting.confirm(MANAGER, preview_id=split.draft.id)
    assert isinstance(distribution, ProfitDistribution) and distribution.odd.wallet_transaction_id is not None
    split_correction = await _correct(capital, distribution.odd.wallet_transaction_id, "-1")

    async with pool.acquire() as con:
        await con.execute("UPDATE transactions SET txn_at=$2 WHERE id=$1", distribution.odd.wallet_transaction_id, _MARCH_END)
        await con.execute(
            "UPDATE transactions SET txn_at=$2 WHERE id=ANY($1::bigint[])",
            [valued_correction, unvalued_correction, split_correction], _APRIL_START,
        )

    dashboard = DashboardReadRepository(pool)
    stats = CrmStatsRepo(pool)
    before_dashboard = (await dashboard.get_snapshot(business_date=date(2024, 3, 31))).reconciliation
    before_profit = await stats.daily_pnl(date(2024, 3, 31), date(2024, 4, 1))

    for _ in range(2):
        march = InterestExpensesResponse.model_validate(
            (await http.get(_PATH, params={"month": "2024-03-01"}, headers=_headers(UserRole.manager))).json(),
        )
        april = InterestExpensesResponse.model_validate(
            (await http.get(_PATH, params={"month": "2024-04-01"}, headers=_headers(UserRole.manager))).json(),
        )
        assert (Decimal(march.rubAmount), Decimal(march.usdtAmount), march.rubTotal) == (
            Decimal(20), Decimal(105), "9032.50",
        )
        assert (Decimal(april.rubAmount), Decimal(april.usdtAmount), april.rubTotal) == (Decimal(0), Decimal(-8), "-901.25")
        assert march.unvaluedUsdtCount == april.unvaluedUsdtCount == 1
        assert {int(row.transactionId) for row in march.entries} == {valued, unvalued, rub}
        assert all(row.postedOn == date(2024, 3, 31) and row.payoutMonth == FEB.start for row in march.entries)
        assert all(row.originalTransactionId is None and row.originalPostedOn is None for row in march.entries)
        assert {int(row.transactionId) for row in april.entries} == {valued_correction, unvalued_correction}
        assert all(row.postedOn == date(2024, 4, 1) and row.payoutMonth == FEB.start for row in april.entries)
        adjustment = next(row for row in april.entries if row.transactionId == str(valued_correction))
        assert adjustment.originalTransactionId == str(valued)
        assert adjustment.originalPostedOn == date(2024, 3, 31)
        assert adjustment.rubRate is not None and Decimal(adjustment.rubRate) == Decimal("90.125")

    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM expenses") == 1
    assert (await dashboard.get_snapshot(business_date=date(2024, 3, 31))).reconciliation == before_dashboard
    assert await stats.daily_pnl(date(2024, 3, 31), date(2024, 4, 1)) == before_profit
