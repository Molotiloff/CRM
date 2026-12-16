CREATE TABLE capital_interest_policy (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    timezone TEXT NOT NULL CHECK (BTRIM(timezone) <> ''),
    day_start TIME NOT NULL,
    deposits_effective TEXT NOT NULL CHECK (deposits_effective IN ('same_day', 'next_day')),
    withdrawals_effective TEXT NOT NULL CHECK (withdrawals_effective IN ('same_day', 'next_day')),
    rounding TEXT NOT NULL CHECK (rounding IN ('total_half_up', 'total_down')),
    approved_by_tg_user_id BIGINT NOT NULL CHECK (approved_by_tg_user_id > 0),
    approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE capital_interest_terms (
    id BIGSERIAL PRIMARY KEY,
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    principal_currency_code TEXT NOT NULL CHECK (principal_currency_code IN ('RUB', 'USDT')),
    effective_from DATE NOT NULL,
    monthly_rate NUMERIC(38,12) NOT NULL CHECK (monthly_rate >= 0 AND monthly_rate <> 'NaN'::numeric),
    rate_unit TEXT NOT NULL CHECK (rate_unit IN ('monthly_fraction', 'monthly_percent')),
    payout_currency_code TEXT NOT NULL CHECK (payout_currency_code IN ('RUB', 'USDT')),
    approved_by_tg_user_id BIGINT NOT NULL CHECK (approved_by_tg_user_id > 0),
    approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_capital_interest_terms_history ON capital_interest_terms(owner_id, principal_currency_code, effective_from, id);

CREATE TABLE capital_split_settings (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    odd_share_owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    other_owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    currency_code TEXT NOT NULL CHECK (currency_code IN ('RUB', 'USDT')),
    precision SMALLINT NOT NULL CHECK (precision BETWEEN 0 AND 8),
    approved_by_tg_user_id BIGINT NOT NULL CHECK (approved_by_tg_user_id > 0),
    approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (odd_share_owner_id <> other_owner_id),
    CHECK (currency_code <> 'RUB' OR precision = 2)
);

CREATE TABLE capital_payout_previews (
    id UUID PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('fixed_interest', 'profit_share')),
    owner_id BIGINT REFERENCES capital_owners(id),
    period DATE NOT NULL CHECK (EXTRACT(DAY FROM period) = 1),
    principal_currency_code TEXT CHECK (principal_currency_code IN ('RUB', 'USDT')),
    payout_currency_code TEXT NOT NULL CHECK (payout_currency_code IN ('RUB', 'USDT')),
    calculated_amount NUMERIC(38,8) NOT NULL CHECK (calculated_amount >= 0 AND calculated_amount <> 'NaN'::numeric),
    approved_amount NUMERIC(38,8) NOT NULL CHECK (approved_amount >= 0 AND approved_amount <> 'NaN'::numeric),
    manual_rub_rate NUMERIC(38,8) CHECK (manual_rub_rate > 0 AND manual_rub_rate <> 'NaN'::numeric),
    snapshot JSONB NOT NULL CHECK (JSONB_TYPEOF(snapshot) = 'object'),
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    expires_at TIMESTAMPTZ NOT NULL,
    superseded_at TIMESTAMPTZ,
    approved_at TIMESTAMPTZ,
    CHECK (
        (kind = 'fixed_interest' AND owner_id IS NOT NULL AND principal_currency_code IS NOT NULL
         AND ((manual_rub_rate IS NOT NULL) = (principal_currency_code <> payout_currency_code)))
        OR (kind = 'profit_share' AND owner_id IS NULL AND principal_currency_code IS NULL AND manual_rub_rate IS NULL)
    )
);
CREATE UNIQUE INDEX uq_capital_fixed_payout_preview_active
    ON capital_payout_previews(owner_id, period, principal_currency_code)
    WHERE kind = 'fixed_interest' AND superseded_at IS NULL;
CREATE UNIQUE INDEX uq_capital_split_payout_preview_active
    ON capital_payout_previews(period) WHERE kind = 'profit_share' AND superseded_at IS NULL;
