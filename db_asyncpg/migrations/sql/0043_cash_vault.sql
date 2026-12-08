CREATE TABLE cash_vault_transfers (
    id BIGSERIAL PRIMARY KEY,
    cash_registry_id BIGINT NOT NULL REFERENCES cash_chat_registry(id),
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL CHECK (message_id > 0),
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    direction TEXT NOT NULL CHECK (direction IN ('to_vault', 'to_cash')),
    amount NUMERIC(38, 2) NOT NULL CHECK (amount > 0),
    vault_balance_after NUMERIC(38, 2) NOT NULL CHECK (vault_balance_after >= 0),
    cash_transaction_id BIGINT NOT NULL UNIQUE REFERENCES transactions(id),
    photo_file_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (chat_id, message_id),
    CHECK (direction <> 'to_vault' OR NULLIF(BTRIM(photo_file_id), '') IS NOT NULL)
);

CREATE INDEX ix_cash_vault_transfers_registry_id
    ON cash_vault_transfers(cash_registry_id, id DESC);
