ALTER TABLE cash_vault_transfers
    DROP CONSTRAINT cash_vault_transfers_direction_check,
    ALTER COLUMN cash_transaction_id DROP NOT NULL,
    ADD CONSTRAINT ck_cash_vault_transfer_direction CHECK (
        (direction IN ('to_vault', 'to_cash') AND cash_transaction_id IS NOT NULL)
        OR (direction IN ('settlement_deposit', 'settlement_withdrawal') AND cash_transaction_id IS NULL)
    );

ALTER TABLE cash_settlements
    ALTER COLUMN cash_transaction_id DROP NOT NULL,
    ADD COLUMN vault_transfer_id BIGINT UNIQUE REFERENCES cash_vault_transfers(id),
    ADD CONSTRAINT ck_cash_settlement_source CHECK (
        num_nonnulls(cash_transaction_id, vault_transfer_id) = 1
        AND (vault_transfer_id IS NULL OR currency_code = 'RUB')
    );
