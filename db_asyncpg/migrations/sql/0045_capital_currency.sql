ALTER TABLE capital_owners
    ADD COLUMN main_wallet_client_id BIGINT REFERENCES clients(id),
    ADD COLUMN payout_kind TEXT,
    ADD CONSTRAINT ck_capital_owners_payout_kind
        CHECK (payout_kind IN ('fixed_interest', 'profit_share'));

ALTER TABLE capital_moves
    ADD COLUMN currency_code TEXT NOT NULL DEFAULT 'RUB',
    ADD COLUMN kind TEXT NOT NULL DEFAULT 'legacy',
    ADD COLUMN manual_rub_rate NUMERIC(38,8),
    ADD COLUMN rub_rate NUMERIC(38,8) GENERATED ALWAYS AS (
        CASE WHEN currency_code = 'RUB' THEN 1 ELSE manual_rub_rate END
    ) STORED NOT NULL,
    ADD COLUMN source_ref TEXT,
    ADD CONSTRAINT uq_capital_moves_source_ref UNIQUE (source_ref),
    ADD CONSTRAINT ck_capital_moves_source_ref
        CHECK (source_ref = BTRIM(source_ref) AND source_ref <> ''),
    ADD CONSTRAINT ck_capital_moves_currency_rate CHECK (
        (currency_code = 'RUB' AND manual_rub_rate IS NULL)
        OR (currency_code = 'USDT' AND manual_rub_rate IS NOT NULL
            AND manual_rub_rate > 0 AND manual_rub_rate <> 'NaN'::numeric)
    ),
    ADD CONSTRAINT ck_capital_moves_kind CHECK (
        (kind = 'legacy' AND currency_code = 'RUB') OR
        (source_ref IS NOT NULL AND idempotency_key IS NOT NULL AND BTRIM(idempotency_key) <> ''
         AND amount <> 'NaN'::numeric
         AND ((kind = 'deposit' AND amount > 0) OR (kind = 'withdrawal' AND amount < 0)))
    );

ALTER TABLE capital_payouts
    DROP CONSTRAINT capital_payouts_owner_id_period_key,
    ADD COLUMN kind TEXT NOT NULL DEFAULT 'legacy',
    ADD COLUMN principal_currency_code TEXT NOT NULL DEFAULT 'RUB',
    ADD COLUMN payout_currency_code TEXT NOT NULL DEFAULT 'RUB',
    ADD CONSTRAINT uq_capital_payouts_owner_period_kind_currency
        UNIQUE (owner_id, period, kind, principal_currency_code),
    ADD CONSTRAINT ck_capital_payouts_currency CHECK (
        principal_currency_code IN ('RUB', 'USDT') AND payout_currency_code IN ('RUB', 'USDT')
    ),
    ADD CONSTRAINT ck_capital_payouts_kind CHECK (
        (kind = 'legacy' AND principal_currency_code = 'RUB' AND payout_currency_code = 'RUB')
        OR (kind = 'fixed_interest' AND EXTRACT(DAY FROM period) = 1)
    );

CREATE VIEW capital_owner_balances AS
SELECT owner_id, currency_code, SUM(amount) AS balance
FROM capital_moves
GROUP BY owner_id, currency_code;

CREATE VIEW capital_balances AS
SELECT currency_code, SUM(balance) AS balance
FROM capital_owner_balances
GROUP BY currency_code;
