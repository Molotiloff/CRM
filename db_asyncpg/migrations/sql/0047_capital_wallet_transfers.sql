ALTER TABLE capital_moves
    ADD COLUMN wallet_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    ADD COLUMN actor_tg_user_id BIGINT CHECK (actor_tg_user_id > 0),
    ADD COLUMN rub_valuation NUMERIC(38,2),
    ADD CONSTRAINT ck_capital_moves_wallet_transfer CHECK (
        wallet_transaction_id IS NULL OR (
            kind IN ('deposit', 'withdrawal') AND actor_tg_user_id IS NOT NULL
            AND source_ref = 'wallet_transaction:' || wallet_transaction_id::text
            AND ((rub_valuation IS NOT NULL) = (currency_code = 'USDT' AND kind = 'deposit'))
        )
    ),
    ADD CONSTRAINT ck_capital_moves_rub_valuation CHECK (
        rub_valuation IS NULL OR (
            currency_code = 'USDT' AND kind = 'deposit'
            AND rub_valuation >= 0 AND rub_valuation <> 'NaN'::numeric
        )
    );

CREATE TABLE capital_wallet_transfer_previews (
    id UUID PRIMARY KEY,
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    wallet_binding_version BIGINT NOT NULL CHECK (wallet_binding_version >= 0),
    client_id BIGINT NOT NULL REFERENCES clients(id),
    wallet_chat_id BIGINT NOT NULL,
    wallet_name TEXT NOT NULL,
    account_id BIGINT NOT NULL REFERENCES client_accounts(id),
    account_precision SMALLINT NOT NULL CHECK (account_precision BETWEEN 0 AND 8),
    currency_code TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
    amount NUMERIC(38,8) NOT NULL CHECK (amount > 0 AND amount <> 'NaN'::numeric),
    manual_rub_rate NUMERIC(38,8),
    move_at DATE NOT NULL,
    comment TEXT,
    wallet_before NUMERIC(38,8) NOT NULL,
    capital_before NUMERIC NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    movement_id BIGINT UNIQUE REFERENCES capital_moves(id),
    CONSTRAINT ck_capital_wallet_transfer_previews_currency_rate CHECK (
        (currency_code = 'RUB' AND manual_rub_rate IS NULL)
        OR (currency_code = 'USDT' AND manual_rub_rate IS NOT NULL
            AND manual_rub_rate > 0 AND manual_rub_rate <> 'NaN'::numeric)
    )
);
