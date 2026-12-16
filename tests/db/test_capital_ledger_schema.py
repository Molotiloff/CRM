from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from functools import partial
from uuid import uuid4

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.ext import asyncio as sqlalchemy_asyncio

from api.read_repositories.dashboard import DashboardReadRepository
from db_asyncpg.repositories.crm_stats import CrmStatsRepo
from db_asyncpg.repositories.firm_positions import FirmPositionsRepo
from services.crm.statistics_service import StatisticsService


async def test_capital_upgrade_preserves_0044_history(
    pool: asyncpg.Pool, test_database_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = f"capital_upgrade_{uuid4().hex}"
    server_settings = {"search_path": schema}
    config = Config("alembic.ini")
    config.attributes.update(sqlalchemy_url=test_database_url, configure_logger=False)
    engine_for_schema = partial(
        sqlalchemy_asyncio.create_async_engine, connect_args={"server_settings": server_settings},
    )

    async with pool.acquire() as admin:
        await admin.execute(f"CREATE SCHEMA {schema}")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(sqlalchemy_asyncio, "create_async_engine", engine_for_schema)
                await asyncio.to_thread(command.upgrade, config, "0044")
                async with asyncpg.create_pool(
                    test_database_url, min_size=1, max_size=2, server_settings=server_settings,
                ) as history:
                    await _check_capital_history_upgrade(history, config)
        finally:
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")


async def _check_capital_history_upgrade(history: asyncpg.Pool, config: Config) -> None:
    business_date = date(2026, 8, 26)
    async with history.acquire() as connection:
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0044"
        owner_id = await connection.fetchval(
            "INSERT INTO capital_owners (name, monthly_rate) VALUES ('Historical owner', 0.02) RETURNING id"
        )
        await connection.execute(
            """
            INSERT INTO capital_moves (owner_id, amount, move_at, comment, idempotency_key)
            VALUES ($1, 750, $2, 'Import', 'historical:1'), ($1, -250, $2, 'Withdrawal', NULL)
            """,
            owner_id, business_date,
        )
        await connection.execute(
            "INSERT INTO capital_payouts (owner_id, period, accrued, paid) VALUES ($1, '2026-08-01', 10, 4)",
            owner_id,
        )
        await connection.execute(
            """
            WITH wallet AS (
                INSERT INTO clients (chat_id, name) VALUES (-405001, 'Legacy wallet') RETURNING id
            )
            INSERT INTO client_accounts (client_id, currency_code, precision, balance)
            SELECT id, 'ОБОРОТ', 2, 125 FROM wallet
            """
        )
        before = await connection.fetch("SELECT * FROM capital_moves ORDER BY id")
        wallet_before = await connection.fetch("SELECT * FROM client_accounts WHERE currency_code = 'ОБОРОТ'")

    await asyncio.to_thread(command.upgrade, config, "0045")

    async with history.acquire() as connection:
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0045"
        moves = await connection.fetch("SELECT * FROM capital_moves ORDER BY id")
        assert [tuple(move)[: len(before[0])] for move in moves] == [tuple(move) for move in before]
        assert [(move["kind"], move["currency_code"], move["rub_rate"], move["source_ref"]) for move in moves] == [
            ("legacy", "RUB", Decimal(1), None), ("legacy", "RUB", Decimal(1), None),
        ]
        owner = await connection.fetchrow(
            "SELECT monthly_rate, main_wallet_client_id, payout_kind FROM capital_owners WHERE id = $1", owner_id,
        )
        assert tuple(owner) == (Decimal("0.02"), None, None)
        payout = await connection.fetchrow(
            """
            SELECT kind, principal_currency_code, payout_currency_code, accrued, paid
            FROM capital_payouts WHERE owner_id = $1
            """,
            owner_id,
        )
        assert tuple(payout) == ("legacy", "RUB", "RUB", Decimal(10), Decimal(4))
        assert await connection.fetch("SELECT * FROM client_accounts WHERE currency_code = 'ОБОРОТ'") == wallet_before

    stats = CrmStatsRepo(history)
    assert (await stats.reconciliation_components())["capital_invested"] == Decimal(500)
    snapshot = await DashboardReadRepository(history).get_snapshot(business_date=business_date)
    assert snapshot.reconciliation.invested_capital == Decimal(500)

    async with history.acquire() as connection:
        client_id = await connection.fetchval("SELECT id FROM clients WHERE chat_id=-405001")
        await connection.execute(
            "UPDATE capital_owners SET main_wallet_client_id=$2 WHERE id=$1", owner_id, client_id,
        )
    await asyncio.to_thread(command.upgrade, config, "0046")
    async with history.acquire() as connection:
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0046"
        binding = await connection.fetchrow(
            "SELECT main_wallet_client_id, wallet_binding_version FROM capital_owners WHERE id=$1", owner_id,
        )
        assert tuple(binding) == (client_id, 0)
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_wallet_binding_history") == 0
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_statement_access") == 0

    await asyncio.to_thread(command.upgrade, config, "0047")
    async with history.acquire() as connection:
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0047"
        contents = await connection.fetch(
            "SELECT amount, currency_code, rub_rate, wallet_transaction_id, actor_tg_user_id, rub_valuation "
            "FROM capital_moves ORDER BY id"
        )
        assert [tuple(move) for move in contents] == [
            (Decimal(750), "RUB", Decimal(1), None, None, None),
            (Decimal(-250), "RUB", Decimal(1), None, None, None),
        ]
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_wallet_transfer_previews") == 0

    await asyncio.to_thread(command.upgrade, config, "0048")
    async with history.acquire() as connection:
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0048"
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_direct_operations") == 0
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_direct_facts") == 0
        assert await connection.fetchval("SELECT balance FROM capital_balances WHERE currency_code='RUB'") == 500

    await asyncio.to_thread(command.upgrade, config, "0049")
    async with history.acquire() as connection:
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0049"
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_interest_policy") == 0
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_interest_terms") == 0
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_split_settings") == 0
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_payout_previews") == 0
        assert await connection.fetchval("SELECT paid FROM capital_payouts WHERE owner_id=$1", owner_id) == 4
        transactions_before = await connection.fetch("SELECT * FROM transactions ORDER BY id")
        outbox_before = await connection.fetch("SELECT * FROM tg_outbox ORDER BY id")

    await asyncio.to_thread(command.upgrade, config, "0050")
    async with history.acquire() as connection:
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0050"
        assert tuple(await connection.fetchrow(
            "SELECT kind, principal_currency_code, accrued, paid, preview_id, wallet_transaction_id, posted_at "
            "FROM capital_payouts WHERE owner_id=$1", owner_id,
        )) == ("legacy", "RUB", Decimal(10), Decimal(4), None, None, None)
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_profit_distributions") == 0
        assert await connection.fetchval("SELECT COUNT(*) FROM capital_payout_corrections") == 0
        assert await connection.fetch("SELECT * FROM transactions ORDER BY id") == transactions_before
        assert await connection.fetch("SELECT * FROM tg_outbox ORDER BY id") == outbox_before


async def test_capital_balances_keep_existing_rub_reports_after_usdt(pool: asyncpg.Pool) -> None:
    business_date = date(2026, 8, 26)
    async with pool.acquire() as connection:
        owner_id = await connection.fetchval("INSERT INTO capital_owners (name) VALUES ('Mixed') RETURNING id")
        usdt_only_id = await connection.fetchval("INSERT INTO capital_owners (name) VALUES ('USDT') RETURNING id")
        inactive_id = await connection.fetchval(
            "INSERT INTO capital_owners (name, is_active) VALUES ('Inactive', FALSE) RETURNING id"
        )
        await connection.execute(
            "INSERT INTO capital_moves (owner_id, amount) VALUES ($1, 600), ($1, -150), ($2, 50)",
            owner_id, inactive_id,
        )

    stats = StatisticsService(CrmStatsRepo(pool), FirmPositionsRepo(pool))
    dashboard = DashboardReadRepository(pool)
    summary_before = await stats.turnover_summary()
    assert summary_before.total_invested == Decimal(450)
    assert {owner.owner_id: owner.invested for owner in summary_before.owners} == {
        owner_id: Decimal(450), usdt_only_id: Decimal(0),
    }
    reconciliation_before = await stats.reconciliation()
    dashboard_before = (await dashboard.get_snapshot(business_date=business_date)).reconciliation
    assert reconciliation_before.capital_invested == dashboard_before.invested_capital == Decimal(500)

    async with pool.acquire() as connection:
        await connection.execute(
            """
            INSERT INTO capital_moves (
                owner_id, amount, currency_code, kind, manual_rub_rate, source_ref, idempotency_key
            ) VALUES
                ($1, 80, 'USDT', 'deposit', 85, 'manual_confirmation:1', 'confirmed:1'),
                ($1, -5, 'USDT', 'withdrawal', 90, 'manual_confirmation:2', 'confirmed:2'),
                ($2, 25, 'USDT', 'deposit', 89.5, 'manual_confirmation:3', 'confirmed:3')
            """,
            owner_id, usdt_only_id,
        )
        totals = await connection.fetch("SELECT currency_code, balance FROM capital_balances ORDER BY currency_code")
        assert [tuple(row) for row in totals] == [("RUB", Decimal(500)), ("USDT", Decimal(100))]
        owner_balances = await connection.fetch(
            "SELECT currency_code, balance FROM capital_owner_balances WHERE owner_id = $1 ORDER BY currency_code",
            owner_id,
        )
        assert [tuple(row) for row in owner_balances] == [("RUB", Decimal(450)), ("USDT", Decimal(75))]
        assert await connection.fetchval(
            "SELECT rub_rate FROM capital_moves WHERE source_ref = 'manual_confirmation:2'"
        ) == Decimal(90)

    assert await stats.turnover_summary() == summary_before
    assert await stats.reconciliation() == reconciliation_before
    assert (await dashboard.get_snapshot(business_date=business_date)).reconciliation == dashboard_before


async def test_capital_schema_enforces_keys_and_currency_constraints(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as connection:
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await connection.execute("INSERT INTO capital_owners (name, main_wallet_client_id) VALUES ('Missing', -1)")
        owner_id = await connection.fetchval("INSERT INTO capital_owners (name) VALUES ('Test owner') RETURNING id")
        insert_move = """
            INSERT INTO capital_moves (
                owner_id, amount, currency_code, kind, manual_rub_rate, source_ref, idempotency_key
            ) VALUES ($1, $2, $3, $4, $5, $6, $7)
        """
        await connection.execute(insert_move, owner_id, 100, "USDT", "deposit", 1, "manual:1", "operation:1")
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_capital_moves_source_ref"):
            await connection.execute(insert_move, owner_id, 100, "RUB", "deposit", None, "manual:1", "operation:2")
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_capital_moves_idempotency"):
            await connection.execute(insert_move, owner_id, 100, "USDT", "deposit", 85, "manual:2", "operation:1")
        with pytest.raises(asyncpg.NotNullViolationError, match="rub_rate"):
            await connection.execute(insert_move, owner_id, 100, "USDT", "deposit", None, "manual:3", "operation:3")
        for rate in (Decimal(0), Decimal(-1), Decimal("NaN")):
            with pytest.raises(asyncpg.CheckViolationError, match="ck_capital_moves_currency_rate"):
                await connection.execute(insert_move, owner_id, 100, "USDT", "deposit", rate, "manual:3", "operation:3")
        with pytest.raises(asyncpg.CheckViolationError, match="ck_capital_moves_kind"):
            await connection.execute(insert_move, owner_id, -100, "RUB", "deposit", None, "manual:3", "operation:3")

        await connection.execute(
            """
            INSERT INTO capital_payouts (owner_id, period, kind, principal_currency_code, accrued)
            VALUES ($1, '2026-08-01', 'fixed_interest', 'RUB', 10),
                   ($1, '2026-08-01', 'fixed_interest', 'USDT', 10)
            """,
            owner_id,
        )
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_capital_payouts_owner_period_kind_currency"):
            await connection.execute(
                """
                INSERT INTO capital_payouts (
                    owner_id, period, kind, principal_currency_code, payout_currency_code, accrued
                ) VALUES ($1, '2026-08-01', 'fixed_interest', 'USDT', 'USDT', 10)
                """,
                owner_id,
            )
