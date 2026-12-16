ALTER TABLE capital_wallet_transfer_previews
    ADD COLUMN capital_reserved_before NUMERIC NOT NULL DEFAULT 0 CHECK (capital_reserved_before >= 0);

CREATE INDEX idx_payment_watch_events_normalized_hash ON payment_watch_events(LOWER(tx_hash));

CREATE TABLE capital_direct_facts (
    source_ref TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
    currency_code TEXT NOT NULL CHECK (currency_code IN ('RUB', 'USDT')),
    amount NUMERIC(38,8) NOT NULL CHECK (amount > 0 AND amount <> 'NaN'::numeric),
    occurred_on DATE NOT NULL,
    confirmed_by_tg_user_id BIGINT NOT NULL CHECK (confirmed_by_tg_user_id > 0),
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cash_settlement_id BIGINT UNIQUE REFERENCES cash_settlements(id),
    cash_desk_move_id BIGINT UNIQUE REFERENCES cash_desk_moves(id),
    payment_event_id BIGINT UNIQUE REFERENCES payment_watch_events(id),
    manual_evidence TEXT CHECK (BTRIM(manual_evidence) <> ''),
    review_reason TEXT CHECK (BTRIM(review_reason) <> ''),
    review_actor_tg_user_id BIGINT CHECK (review_actor_tg_user_id > 0),
    review_at TIMESTAMPTZ,
    CHECK (NUM_NONNULLS(cash_settlement_id, cash_desk_move_id, payment_event_id, manual_evidence) = 1
        OR (cash_settlement_id IS NULL AND cash_desk_move_id IS NULL
            AND payment_event_id IS NOT NULL AND manual_evidence IS NOT NULL)),
    CHECK (NUM_NONNULLS(review_reason, review_actor_tg_user_id, review_at) IN (0, 3))
);

CREATE TABLE capital_direct_operations (
    id UUID PRIMARY KEY,
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
    currency_code TEXT NOT NULL,
    amount NUMERIC(38,8) NOT NULL CHECK (amount > 0 AND amount <> 'NaN'::numeric),
    manual_rub_rate NUMERIC(38,8),
    move_at DATE NOT NULL,
    comment TEXT,
    capital_before NUMERIC NOT NULL,
    reserved_before NUMERIC NOT NULL CHECK (reserved_before >= 0),
    expires_at TIMESTAMPTZ NOT NULL,
    state TEXT NOT NULL DEFAULT 'preview' CHECK (state IN ('preview', 'reserved', 'review', 'posted', 'cancelled')),
    fact_ref TEXT REFERENCES capital_direct_facts(source_ref),
    movement_id BIGINT UNIQUE REFERENCES capital_moves(id),
    CHECK ((state = 'posted') = (movement_id IS NOT NULL)),
    CHECK (state <> 'posted' OR fact_ref IS NOT NULL),
    CHECK (kind = 'withdrawal' OR (fact_ref IS NOT NULL AND state <> 'reserved')),
    CONSTRAINT ck_capital_direct_operations_currency_rate CHECK (
        (currency_code = 'RUB' AND manual_rub_rate IS NULL)
        OR (currency_code = 'USDT' AND manual_rub_rate > 0 AND manual_rub_rate IS NOT NULL
            AND manual_rub_rate <> 'NaN'::numeric)
    )
);
CREATE INDEX idx_capital_direct_active_reservations ON capital_direct_operations(owner_id, currency_code)
    WHERE kind = 'withdrawal' AND state IN ('reserved', 'review');

CREATE TABLE capital_direct_fact_claims (
    fact_ref TEXT PRIMARY KEY REFERENCES capital_direct_facts(source_ref),
    operation_id UUID NOT NULL REFERENCES capital_direct_operations(id)
);

CREATE TABLE capital_direct_operation_events (
    id BIGSERIAL PRIMARY KEY,
    operation_id UUID NOT NULL REFERENCES capital_direct_operations(id),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'review', 'posted', 'cancelled')),
    fact_ref TEXT REFERENCES capital_direct_facts(source_ref),
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    reason TEXT CHECK (BTRIM(reason) <> ''),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_capital_direct_operation_events ON capital_direct_operation_events(operation_id, id);
