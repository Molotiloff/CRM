ALTER TABLE capital_owners
    ADD COLUMN wallet_binding_version BIGINT NOT NULL DEFAULT 0,
    ADD CONSTRAINT ck_capital_owners_wallet_binding_version CHECK (wallet_binding_version >= 0);

CREATE TABLE capital_wallet_binding_history (
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    version BIGINT NOT NULL CHECK (version > 0),
    previous_client_id BIGINT REFERENCES clients(id),
    client_id BIGINT NOT NULL REFERENCES clients(id),
    changed_by_tg_user_id BIGINT NOT NULL CHECK (changed_by_tg_user_id > 0),
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (owner_id, version),
    CHECK (previous_client_id IS DISTINCT FROM client_id)
);

CREATE TABLE capital_statement_access (
    owner_id BIGINT PRIMARY KEY REFERENCES capital_owners(id),
    telegram_user_id BIGINT CHECK (telegram_user_id > 0),
    version BIGINT NOT NULL CHECK (version > 0),
    confirmed_by_tg_user_id BIGINT NOT NULL CHECK (confirmed_by_tg_user_id > 0),
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_capital_statement_access_telegram_user_id UNIQUE (telegram_user_id)
);
