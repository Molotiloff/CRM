from __future__ import annotations

import asyncpg

from services.capital.direct_models import usdt_source_ref


async def lock_usdt_source(connection: asyncpg.Connection, source_ref: str) -> None:
    await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", source_ref)


async def usdt_claimed_by_capital(connection: asyncpg.Connection, tx_hash: str) -> bool:
    source_ref = usdt_source_ref(tx_hash)
    await lock_usdt_source(connection, source_ref)
    return bool(await connection.fetchval(
        "SELECT EXISTS (SELECT 1 FROM capital_direct_fact_claims WHERE fact_ref=$1)", source_ref,
    ))
