from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import asyncpg
import httpx
import pytest_asyncio

from api.app import create_api_app
from api.auth import create_access_token
from api.read_repositories.dashboard import DashboardReadRepository
from api.schemas.turnover import TurnoverResponse
from app.container import ApplicationContainer
from domain.user_role import UserRole
from services.capital.models import CreateCapitalOwner, PayoutKind
from services.capital.payout_models import FixedInterestCommand, ProfitSplitCommand
from services.capital.payout_posting_models import FixedPayoutPosting, PayoutCorrectionCommand
from tests.db.test_capital_payout_postings import _approve_split_settings
from tests.db.test_capital_payout_previews import (
    FEB,
    MANAGER,
    RUB,
    _approve_rules,
    _approve_terms,
    _bind_wallet,
    _fixed_owner,
)
from tests.fakes import FakeMessenger
from tests.unit.test_application_container import _config

_PATH = "/api/v1/turnover"
_CONFIG = replace(_config(), main_dashboard_source_mode="db_only")
_USER_IDS = {role: 985_001 + index for index, role in enumerate(UserRole)}


@pytest_asyncio.fixture
async def turnover_http(pool: asyncpg.Pool):
    async with pool.acquire() as con:
        await con.executemany(
            "INSERT INTO users (tg_user_id, display_name, role) VALUES ($1,'Synthetic CRM reader',$2) "
            "ON CONFLICT (tg_user_id) DO UPDATE SET role=EXCLUDED.role, is_active=TRUE",
            [(user, role.value) for role, user in _USER_IDS.items()],
        )
    container = ApplicationContainer.build(_CONFIG, pool, messenger=FakeMessenger())
    app = create_api_app(_CONFIG, container=container)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://isolated.test") as http:
        yield http, container


def _headers(role: UserRole) -> dict[str, str]:
    token = create_access_token(tg_user_id=_USER_IDS[role], secret=_CONFIG.crm_jwt_secret, ttl_seconds=60)
    return {"Authorization": f"Bearer {token}"}


async def test_turnover_requires_an_active_crm_reader_and_is_read_only(
    pool: asyncpg.Pool, turnover_http: tuple[httpx.AsyncClient, ApplicationContainer],
) -> None:
    http, _ = turnover_http
    assert (await http.get(_PATH)).status_code == 401
    assert (await http.get(_PATH, headers=_headers(UserRole.cashier))).status_code == 403
    for role in (UserRole.manager, UserRole.accountant, UserRole.owner, UserRole.admin):
        response = await http.get(_PATH, headers=_headers(role))
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
        assert response.json() == {"balances": [], "owners": [], "recentMovements": [], "recentPayouts": []}
    assert (await http.post(_PATH, headers=_headers(UserRole.admin), json={})).status_code == 405
    async with pool.acquire() as con:
        await con.execute("UPDATE users SET is_active=FALSE WHERE tg_user_id=$1", _USER_IDS[UserRole.manager])
    assert (await http.get(_PATH, headers=_headers(UserRole.manager))).status_code == 401


async def test_turnover_matches_statements_and_keeps_dashboard_rubles_unchanged(
    pool: asyncpg.Pool, turnover_http: tuple[httpx.AsyncClient, ApplicationContainer],
) -> None:
    http, container = turnover_http
    capital = container.capital
    owner_id, _ = await _fixed_owner(pool)
    odd = await capital.owners.create(MANAGER, CreateCapitalOwner(name="Synthetic odd", payout_kind=PayoutKind.PROFIT_SHARE))
    other = await capital.owners.create(MANAGER, CreateCapitalOwner(name="Synthetic other", payout_kind=PayoutKind.PROFIT_SHARE))
    await _bind_wallet(pool, odd.owner_id, "RUB")
    await _approve_rules(pool)
    await _approve_terms(pool, owner_id)
    await _approve_split_settings(pool, odd.owner_id, other.owner_id)
    personal = await capital.statement_access.preview(MANAGER, owner_id=owner_id, telegram_user_id=90001)
    await capital.statement_access.confirm(MANAGER, personal)
    async with pool.acquire() as con:
        archived_id = await con.fetchval("INSERT INTO capital_owners (name, is_active) VALUES ('Synthetic archive', FALSE) RETURNING id")
        await con.execute(
            """
            INSERT INTO capital_moves (owner_id, amount, move_at)
            VALUES ($1, 750.01, '2024-01-30'), ($1, -250, '2024-01-31'), ($2, 20, '2024-01-01')
            """,
            owner_id, archived_id,
        )
        await con.execute(
            "INSERT INTO capital_payouts (owner_id, period, accrued, paid) VALUES ($1, '2024-01-01', 10, 4)",
            owner_id,
        )

    dashboard = DashboardReadRepository(pool)
    business_date = date(2024, 3, 5)
    before = (await dashboard.get_snapshot(business_date=business_date)).reconciliation.invested_capital
    assert before == Decimal("520.01")
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_moves (owner_id, amount, move_at, kind, currency_code, manual_rub_rate, source_ref, idempotency_key)
            VALUES ($1, 9007199254740993.00000001, '2024-02-02', 'deposit', 'USDT', 90, 'synthetic:usdt-1', 'synthetic:usdt-1'),
                   ($2, 0.1, '2024-02-03', 'deposit', 'USDT', 90, 'synthetic:usdt-2', 'synthetic:usdt-2')
            """,
            owner_id, other.owner_id,
        )
    fixed = await capital.fixed_interest.preview(MANAGER, FixedInterestCommand(owner_id, FEB, RUB, Decimal(100), Decimal("0.4")))
    await capital.fixed_interest.approve(MANAGER, preview_id=fixed.draft.id)
    fixed_post = await capital.payout_posting.confirm(MANAGER, preview_id=fixed.draft.id)
    assert isinstance(fixed_post, FixedPayoutPosting) and fixed_post.wallet_transaction_id is not None
    correction = await capital.payout_corrections.preview(MANAGER, PayoutCorrectionCommand(
        original_transaction_id=fixed_post.wallet_transaction_id, amount_delta=Decimal("-0.1"), reason="Synthetic correction",
    ))
    await capital.payout_corrections.confirm(MANAGER, preview_id=correction.id)
    split = await capital.profit_split.preview(MANAGER, ProfitSplitCommand(FEB, Decimal("10.01")))
    await capital.profit_split.approve(MANAGER, preview_id=split.draft.id)
    await capital.payout_posting.confirm(MANAGER, preview_id=split.draft.id)

    token = _headers(UserRole.manager)["Authorization"].removeprefix("Bearer ")
    http.cookies.set("crm_access_token", token)
    response = await http.get(_PATH)
    assert response.status_code == 200, response.text
    data = TurnoverResponse.model_validate(response.json())
    balances = {row.currency: row.amount for row in data.balances}
    assert balances == {"RUB": "500.01000000", "USDT": "9007199254740993.10000001"}
    assert len(data.balances) == 2
    personal_statement = await capital.statements.personal(90001)
    assert personal_statement == await capital.statements.work(MANAGER, owner_id=owner_id)
    api_owners = {int(row.id): row for row in data.owners}
    assert set(api_owners) == {owner_id, odd.owner_id, other.owner_id}
    assert {row.currency: Decimal(row.amount) for row in api_owners[owner_id].balances if row.amount is not None} == {
        row.currency.value: row.amount for row in personal_statement.balances
    }
    assert [(row.currency, Decimal(row.amount)) for row in data.recentMovements if row.ownerId == str(owner_id)] == [
        (row.currency.value, row.amount) for row in personal_statement.movements
    ]
    assert {(row.kind, row.status, row.ownerId, Decimal(row.amount), row.currency) for row in data.recentPayouts} == {
        ("legacy", "partial", str(owner_id), Decimal(10), "RUB"),
        ("fixed_interest", "posted", str(owner_id), Decimal("0.4"), "USDT"),
        ("correction", "posted", str(owner_id), Decimal("-0.1"), "USDT"),
        ("profit_share", "posted", str(odd.owner_id), Decimal("5.01"), "RUB"),
        ("profit_share", "pending", str(other.owner_id), Decimal("5.00"), "RUB"),
    }
    pending = next(row for row in data.recentPayouts if row.status == "pending")
    assert pending.paidAmount is None
    assert "90001" not in response.text and "Synthetic correction" not in response.text
    assert (await dashboard.get_snapshot(business_date=business_date)).reconciliation.invested_capital == before


async def test_turnover_bounds_activity_but_reads_full_native_balance(
    pool: asyncpg.Pool, turnover_http: tuple[httpx.AsyncClient, ApplicationContainer],
) -> None:
    http, _ = turnover_http
    async with pool.acquire() as con:
        owner_id = await con.fetchval("INSERT INTO capital_owners (name) VALUES ('Synthetic history') RETURNING id")
        await con.execute(
            "INSERT INTO capital_moves (owner_id, amount, move_at) "
            "SELECT $1, 1, DATE '2024-01-01' + day::integer FROM generate_series(0, 60) AS day",
            owner_id,
        )
    data = TurnoverResponse.model_validate((await http.get(_PATH, headers=_headers(UserRole.manager))).json())
    assert data.balances[0].amount == "61.00000000"
    assert len(data.recentMovements) == 50
    assert (data.recentMovements[0].date, data.recentMovements[-1].date) == (date(2024, 3, 1), date(2024, 1, 12))
