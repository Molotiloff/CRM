ALTER TABLE capital_payouts
    ADD COLUMN preview_id UUID UNIQUE REFERENCES capital_payout_previews(id),
    ADD COLUMN wallet_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    ADD COLUMN posted_by_tg_user_id BIGINT CHECK (posted_by_tg_user_id > 0),
    ADD COLUMN posted_at TIMESTAMPTZ,
    ADD CONSTRAINT ck_capital_payouts_posting CHECK (
        (preview_id IS NULL AND wallet_transaction_id IS NULL AND posted_by_tg_user_id IS NULL AND posted_at IS NULL)
        OR (preview_id IS NOT NULL AND kind='fixed_interest' AND posted_by_tg_user_id IS NOT NULL AND posted_at IS NOT NULL
            AND paid >= 0 AND paid <> 'NaN'::numeric AND ((wallet_transaction_id IS NOT NULL) = (paid > 0)))
    );

CREATE TABLE capital_profit_distributions (
    period DATE PRIMARY KEY CHECK (EXTRACT(DAY FROM period) = 1),
    currency_code TEXT NOT NULL CHECK (currency_code IN ('RUB', 'USDT')),
    total NUMERIC(38,8) NOT NULL CHECK (total >= 0 AND total <> 'NaN'::numeric),
    initial_preview_id UUID NOT NULL UNIQUE REFERENCES capital_payout_previews(id)
);

CREATE TABLE capital_profit_shares (
    period DATE NOT NULL REFERENCES capital_profit_distributions(period),
    slot TEXT NOT NULL CHECK (slot IN ('odd', 'other')),
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    amount NUMERIC(38,8) NOT NULL CHECK (amount >= 0 AND amount <> 'NaN'::numeric),
    preview_id UUID NOT NULL REFERENCES capital_payout_previews(id),
    wallet_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    posted_by_tg_user_id BIGINT CHECK (posted_by_tg_user_id > 0),
    posted_at TIMESTAMPTZ,
    PRIMARY KEY (period, slot),
    CHECK ((posted_by_tg_user_id IS NULL) = (posted_at IS NULL)),
    CHECK ((wallet_transaction_id IS NOT NULL) = (posted_at IS NOT NULL AND amount > 0))
);
CREATE INDEX idx_capital_profit_shares_owner ON capital_profit_shares(owner_id, period);

CREATE TABLE capital_payout_corrections (
    id UUID PRIMARY KEY,
    original_transaction_id BIGINT NOT NULL REFERENCES transactions(id),
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    client_id BIGINT NOT NULL REFERENCES clients(id),
    account_id BIGINT NOT NULL REFERENCES client_accounts(id),
    chat_id BIGINT NOT NULL,
    currency_code TEXT NOT NULL CHECK (currency_code IN ('RUB', 'USDT')),
    precision SMALLINT NOT NULL CHECK (precision BETWEEN 0 AND 8),
    amount_delta NUMERIC(38,8) NOT NULL CHECK (amount_delta <> 0 AND amount_delta <> 'NaN'::numeric),
    balance_before NUMERIC(38,8) NOT NULL,
    reason TEXT NOT NULL CHECK (BTRIM(reason) <> ''),
    expires_at TIMESTAMPTZ NOT NULL,
    wallet_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    posted_at TIMESTAMPTZ,
    CHECK ((wallet_transaction_id IS NULL) = (posted_at IS NULL))
);
CREATE INDEX idx_capital_payout_corrections_original ON capital_payout_corrections(original_transaction_id);
