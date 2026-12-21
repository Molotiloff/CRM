-- =============================================================================
-- КАНОН СХЕМЫ (читаемый слепок). Схема версионируется Alembic
-- (db_asyncpg/migrations/, workflow_crm.md C0.1): любое изменение схемы —
-- новая ревизия в versions/ + синхронное обновление этого файла.
-- Применять schema.sql напрямую не нужно: бот на старте сам делает
-- `alembic upgrade head` (db_asyncpg/migrator.AlembicMigrator).
-- =============================================================================

-- Клиенты (Telegram-чаты) ------------------------------------------------------
CREATE TABLE IF NOT EXISTS clients (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    client_group TEXT,
    telegram_invite_link TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    deactivated_at TIMESTAMPTZ,
    closed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_clients_active ON clients(is_active);


-- Счета клиента (валюты) -------------------------------------------------------
CREATE TABLE IF NOT EXISTS client_accounts (
    id BIGSERIAL PRIMARY KEY,
    client_id BIGINT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    currency_code TEXT NOT NULL,                       -- хранить в UPPER на уровне приложения
    precision SMALLINT NOT NULL CHECK (precision BETWEEN 0 AND 8),
    balance NUMERIC(38,8) NOT NULL DEFAULT 0,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deactivated_at TIMESTAMPTZ,
    UNIQUE (client_id, currency_code)
);
CREATE INDEX IF NOT EXISTS ix_client_accounts_client ON client_accounts(client_id);


-- Группы/категории операций (необязательно использовать) -----------------------
CREATE TABLE IF NOT EXISTS txn_groups (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);


-- Исполнители/акторы (кто провёл операцию) — опционально -----------------------
CREATE TABLE IF NOT EXISTS actors (
    id BIGSERIAL PRIMARY KEY,
    display_name TEXT NOT NULL,
    external_ref TEXT
);


-- Менеджеры (доступ к управляющим командам) ------------------------------------
CREATE TABLE IF NOT EXISTS managers (
    user_id BIGINT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- Транзакции по счетам клиента (immutable аудит: amount + balance_after) --------
CREATE TABLE IF NOT EXISTS transactions (
    id BIGSERIAL PRIMARY KEY,
    client_id BIGINT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    account_id BIGINT NOT NULL REFERENCES client_accounts(id) ON DELETE CASCADE,
    txn_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    amount NUMERIC(38,8) NOT NULL,            -- знаковая величина
    balance_after NUMERIC(38,8) NOT NULL,     -- остаток после операции
    group_id INTEGER REFERENCES txn_groups(id),
    actor_id BIGINT REFERENCES actors(id),
    comment TEXT,
    source TEXT,
    idempotency_key TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_tx_account_time ON transactions(account_id, txn_at, id);
CREATE INDEX IF NOT EXISTS ix_tx_client_time ON transactions(client_id, txn_at, id);
-- Идемпотентность денежных операций: один ключ на клиента
CREATE UNIQUE INDEX IF NOT EXISTS uq_tx_client_idem
    ON transactions(client_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- Хранилище наличных (cash_chat_registry — миграции 0010 и 0022) --------------
CREATE TABLE IF NOT EXISTS cash_vault_transfers (
    id BIGSERIAL PRIMARY KEY,
    cash_registry_id BIGINT NOT NULL REFERENCES cash_chat_registry(id),
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL CHECK (message_id > 0),
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    direction TEXT NOT NULL,
    amount NUMERIC(38, 2) NOT NULL CHECK (amount > 0),
    vault_balance_after NUMERIC(38, 2) NOT NULL CHECK (vault_balance_after >= 0),
    cash_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    photo_file_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (chat_id, message_id),
    CONSTRAINT ck_cash_vault_transfer_direction CHECK (
        (direction IN ('to_vault', 'to_cash') AND cash_transaction_id IS NOT NULL)
        OR (direction IN ('settlement_deposit', 'settlement_withdrawal') AND cash_transaction_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS ix_cash_vault_transfers_registry_id
    ON cash_vault_transfers(cash_registry_id, id DESC);

-- Расписание заявок по городам -------------------------------------------------
CREATE TABLE IF NOT EXISTS request_schedule_entries (
    id BIGSERIAL PRIMARY KEY,
    req_id TEXT NOT NULL UNIQUE,
    city TEXT NOT NULL,
    hhmm TEXT,
    request_kind TEXT NOT NULL,
    line_text TEXT NOT NULL,
    client_name TEXT NOT NULL,
    request_chat_id BIGINT NOT NULL,
    request_message_id BIGINT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_request_schedule_entries_city_active_hhmm
    ON request_schedule_entries(city, is_active, hhmm);
CREATE INDEX IF NOT EXISTS idx_request_schedule_entries_request_msg
    ON request_schedule_entries(request_chat_id, request_message_id);


-- Сводные «доски» расписания (одно сообщение на город) -------------------------
CREATE TABLE IF NOT EXISTS request_schedule_boards (
    city TEXT PRIMARY KEY,
    board_chat_id BIGINT NOT NULL,
    board_message_id BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- Связки заявок обмена (клиентское ↔ чат заявок ↔ Google Sheets) ---------------
CREATE TABLE IF NOT EXISTS exchange_request_links (
    client_req_id TEXT PRIMARY KEY,
    table_req_id TEXT NOT NULL,
    client_chat_id BIGINT,
    client_message_id BIGINT,
    request_chat_id BIGINT,
    request_message_id BIGINT,
    request_text TEXT,
    is_table_done BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    table_in_cur TEXT,
    table_out_cur TEXT,
    table_in_amount NUMERIC(38,8),
    table_out_amount NUMERIC(38,8),
    table_rate NUMERIC(38,8)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_exchange_request_links_table_req_id
    ON exchange_request_links(table_req_id);

CREATE TABLE IF NOT EXISTS exchange_request_edits (
    client_req_id TEXT NOT NULL REFERENCES exchange_request_links(client_req_id) ON DELETE CASCADE,
    operation_key TEXT NOT NULL,
    PRIMARY KEY (client_req_id, operation_key)
);


-- Движения по «акту» (привязка транзакций к заявке в чате заявок) ---------------
CREATE TABLE IF NOT EXISTS act_request_transactions (
    id BIGSERIAL PRIMARY KEY,
    req_id TEXT NOT NULL,
    table_req_id TEXT,
    request_chat_id BIGINT NOT NULL,
    request_message_id BIGINT NOT NULL,
    transaction_id BIGINT NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
    direction TEXT NOT NULL CHECK (direction IN ('IN', 'OUT')),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'CANCELED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    canceled_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_act_request_transactions_transaction_id
    ON act_request_transactions(transaction_id);
CREATE INDEX IF NOT EXISTS idx_act_request_transactions_req_id
    ON act_request_transactions(req_id);
CREATE INDEX IF NOT EXISTS idx_act_request_transactions_chat_status_created
    ON act_request_transactions(request_chat_id, status, created_at, id);
CREATE INDEX IF NOT EXISTS idx_act_request_transactions_table_req_id
    ON act_request_transactions(table_req_id);


-- Отслеживание входящих TRON-платежей ------------------------------------------
CREATE TABLE IF NOT EXISTS payment_watches (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT,                                  -- FK добавляется после CREATE TABLE deals
    chat_id BIGINT NOT NULL,
    reply_message_id BIGINT NOT NULL,
    address TEXT NOT NULL,
    our_address TEXT NOT NULL,
    created_by_user_id BIGINT,
    mode TEXT NOT NULL CHECK (mode IN ('SINGLE', 'TEST_THEN_MAIN')),
    phase TEXT NOT NULL CHECK (phase IN ('TEST', 'MAIN')),
    status TEXT NOT NULL CHECK (status IN ('WATCHING', 'TIMED_OUT', 'COMPLETED', 'STOPPED')),
    timeout_at TIMESTAMPTZ NOT NULL,
    continue_count INTEGER NOT NULL DEFAULT 0,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_checked_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    stopped_at TIMESTAMPTZ,
    timed_out_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    notice_message_id BIGINT,
    chat_name TEXT
);
CREATE INDEX IF NOT EXISTS idx_payment_watches_status_timeout
    ON payment_watches(status, timeout_at, id);
CREATE INDEX IF NOT EXISTS idx_payment_watches_chat_reply
    ON payment_watches(chat_id, reply_message_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_payment_watches_deal
    ON payment_watches(deal_id, created_at DESC) WHERE deal_id IS NOT NULL;


-- События по отслеживанию платежей (тестовый/основной перевод) ------------------
CREATE TABLE IF NOT EXISTS payment_watch_events (
    id BIGSERIAL PRIMARY KEY,
    watch_id BIGINT NOT NULL REFERENCES payment_watches(id) ON DELETE CASCADE,
    tx_hash TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('TEST', 'MAIN')),
    direction TEXT NOT NULL CHECK (direction IN ('IN', 'OUT')),
    amount NUMERIC(38,8) NOT NULL,
    token_symbol TEXT NOT NULL,
    confirmations INTEGER NOT NULL,
    block_ts TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (watch_id, tx_hash)
);
CREATE INDEX IF NOT EXISTS idx_payment_watch_events_watch_created
    ON payment_watch_events(watch_id, created_at, id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_watch_events_tx_hash
    ON payment_watch_events(tx_hash);
CREATE INDEX IF NOT EXISTS idx_payment_watch_events_normalized_hash
    ON payment_watch_events(LOWER(tx_hash));


-- Ордера по курсу (срабатывают при достижении target_ask) -----------------------
CREATE TABLE IF NOT EXISTS rate_orders (
    id BIGSERIAL PRIMARY KEY,
    client_chat_id BIGINT NOT NULL,
    client_name TEXT NOT NULL,
    requested_rate NUMERIC(18,8) NOT NULL,
    commission NUMERIC(18,8),
    target_ask NUMERIC(18,8),
    status TEXT NOT NULL DEFAULT 'draft',
    order_chat_id BIGINT,
    order_message_id BIGINT,
    created_by_user_id BIGINT,
    activated_by_user_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    activated_at TIMESTAMPTZ,
    triggered_at TIMESTAMPTZ,
    notified_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_rate_orders_status ON rate_orders(status);
CREATE INDEX IF NOT EXISTS idx_rate_orders_target_ask ON rate_orders(target_ask);


-- Настройки приложения (key/value) ---------------------------------------------
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- «Живые» сообщения (одно редактируемое сообщение на ключ в чате) ---------------
CREATE TABLE IF NOT EXISTS live_messages (
    chat_id BIGINT NOT NULL,
    message_key TEXT NOT NULL,
    message_id BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (chat_id, message_key)
);
CREATE INDEX IF NOT EXISTS idx_live_messages_message_key ON live_messages(message_key);


-- Генератор номеров заявок (table_req_id), монотонный, начинается со 100000 -----
CREATE SEQUENCE IF NOT EXISTS request_id_seq START WITH 100000 INCREMENT BY 1;
COMMENT ON SEQUENCE request_id_seq IS 'Последовательные номера заявок (монотонные)';


-- =============================================================================
-- CRM (workflow_crm.md раздел 3.2): сделки, пользователи, бухгалтерия, статистики
-- Синхронизировано с db_asyncpg/migrations/2026-07-08_crm_core.sql
-- =============================================================================

-- Пользователи CRM и роли -----------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id BIGSERIAL PRIMARY KEY,
    tg_user_id BIGINT UNIQUE NOT NULL,           -- seed из managers.user_id
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('cashier','manager','accountant','owner','admin')),
    cities TEXT[] NOT NULL DEFAULT '{}',         -- для кассиров: свои города
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Контрагенты (лист «Контрагенты», карточка сделки: «% который нужно отдать КТ»)
CREATE TABLE IF NOT EXISTS counterparties (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    default_fee_percent NUMERIC(9,4),            -- фикс. процент из карточки КТ
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    comment TEXT
);

-- Сделки: единая шапка для всех 10 типов из CRM.pdf ----------------------------
-- Типоспецифичные поля живут в body (JSONB), контракт по типам:
--   sale:     {currency, qty, entry_rate, exit_rate, buy_amount, sale_amount,
--              spread, kt_spread, kt_amount, our_profit}
--             (лист «Продажа»: Валюта, Кол-во, Вход, Выход, Сумма покупки,
--              Сумма продажи, Спред, КТ Спред, КТ Сумма, наша прибыль)
--   purchase: {currency, qty, rate, rub_amount, seller}
--             (лист «Покупка»: Валюта, Сумма, Курс, В рубле, Продавец)
--   transfer_city: {transfer_kind, city_to, our_fee, kt_fee, amount, payout_amount}
--   conversion/yuan/invoice: {currency, amount, usdt_rate, usdt_amount, kt_usdt_amount}
--   deposit/withdrawal/delivery: {amount, denomination, courier_user_id,
--              courier_reward, address, scheduled_at}
--   profit:   {amount_expr}
--   best_change: {operation_kind, qty_usdt, market_rate_rub, client_rate_rub,
--                 unit_spread_rub, gross_spread_rub,
--                 platform_fee_rub_equivalent, platform_fee_usdt,
--                 profit_pool_rub, partner_share_rub, skyex_profit_rub}
CREATE TABLE IF NOT EXISTS deals (
    id BIGSERIAL PRIMARY KEY,
    deal_no BIGINT NOT NULL DEFAULT nextval('request_id_seq'),   -- сквозной номер
    deal_type TEXT NOT NULL CHECK (deal_type IN
        ('sale','purchase','deposit','withdrawal','delivery','transfer_city',
         'conversion','yuan','invoice','profit','best_change','client_transfer')),
    city TEXT NOT NULL DEFAULT 'Екб',
    client_id BIGINT REFERENCES clients(id),
    counterparty_id BIGINT REFERENCES counterparties(id),
    status TEXT NOT NULL DEFAULT 'new' CHECK (status IN
        ('new','fixed','awaiting_payment','balance_check','in_delivery',
         'ready_for_cash_settlement',
         'done','canceled')),
    created_by BIGINT REFERENCES users(id),      -- «кто создал сделку» (из PDF)
    source TEXT NOT NULL DEFAULT 'crm'           -- 'tg_bot' | 'crm' | 'import'
        CHECK (source IN ('tg_bot','crm','import')),
    comment TEXT,
    penalty NUMERIC(38,8),                       -- «потом добавим строчку штраф»
    tronscan_url TEXT,                           -- чек по usdt-расчётам
    body JSONB NOT NULL DEFAULT '{}',
    profit NUMERIC(38,8),                        -- «Прибыль» строки журнала (до вычета КТ),
                                                 -- денормализовано для отчётов
    deal_at DATE NOT NULL DEFAULT CURRENT_DATE,  -- дата журнала (стата группируется по ней,
                                                 -- у импортированной истории != created_at)
    -- связь со старым контуром (пока живут оба):
    exchange_client_req_id TEXT REFERENCES exchange_request_links(client_req_id),
    source_kind TEXT,                            -- exchange | cash
    source_ref TEXT,                             -- стабильный id команды в исходном контуре
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_deals_active
    ON deals(status) WHERE status NOT IN ('done','canceled');
CREATE INDEX IF NOT EXISTS idx_deals_client_created ON deals(client_id, created_at);
CREATE INDEX IF NOT EXISTS idx_deals_type_deal_at ON deals(deal_type, deal_at);
CREATE INDEX IF NOT EXISTS idx_deals_city_deal_at ON deals(city, deal_at);
CREATE INDEX IF NOT EXISTS idx_deals_deal_at ON deals(deal_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_deals_deal_no ON deals(deal_no);
CREATE UNIQUE INDEX IF NOT EXISTS uq_deals_source_ref
    ON deals(source, source_kind, source_ref) WHERE source_ref IS NOT NULL;

DO $$ BEGIN
    ALTER TABLE payment_watches
        ADD CONSTRAINT payment_watches_deal_id_fkey
        FOREIGN KEY (deal_id) REFERENCES deals(id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- updated_at автоматом
CREATE OR REPLACE FUNCTION crm_touch_updated_at() RETURNS trigger AS $$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_deals_touch_updated ON deals;
CREATE TRIGGER trg_deals_touch_updated
    BEFORE UPDATE ON deals
    FOR EACH ROW EXECUTE FUNCTION crm_touch_updated_at();

-- Денежные «ноги» сделки: связь с журналом transactions -------------------------
CREATE TABLE IF NOT EXISTS deal_legs (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    transaction_id BIGINT REFERENCES transactions(id),
    direction TEXT NOT NULL CHECK (direction IN ('IN','OUT')),
    currency_code TEXT NOT NULL,
    amount NUMERIC(38,8) NOT NULL,
    rate NUMERIC(38,8),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','CANCELED'))
);
CREATE INDEX IF NOT EXISTS idx_deal_legs_deal ON deal_legs(deal_id);

-- Расчётные счета BestChange. Четыре фонда прибыли ведутся в RUB, комиссия
-- CoinDrop — в USDT. Это не client/internal accounts и в балансовые итоги
-- главной повторно не входит. --------------------------------------------------
CREATE TABLE IF NOT EXISTS best_change_month_closures (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    period_month DATE NOT NULL CHECK (period_month = date_trunc('month', period_month)::date),
    purchase_tym_rub NUMERIC(38,8) NOT NULL,
    sale_tym_rub NUMERIC(38,8) NOT NULL,
    purchase_chlb_rub NUMERIC(38,8) NOT NULL,
    sale_chlb_rub NUMERIC(38,8) NOT NULL,
    profit_pool_rub NUMERIC(38,8) NOT NULL,
    partner_share_rub NUMERIC(38,8) NOT NULL,
    skyex_profit_rub NUMERIC(38,8) NOT NULL,
    platform_fee_accrued_usdt NUMERIC(38,8) NOT NULL,
    platform_fee_paid_usdt NUMERIC(38,8) NOT NULL DEFAULT 0,
    platform_fee_delta_usdt NUMERIC(38,8) NOT NULL,
    payment_reference TEXT,
    deal_ids JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(deal_ids) = 'array'),
    status TEXT NOT NULL DEFAULT 'closed' CHECK (status IN ('closed', 'reversed')),
    closed_by BIGINT NOT NULL REFERENCES users(id),
    closed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    idempotency_key TEXT NOT NULL UNIQUE,
    reversal_of_id BIGINT REFERENCES best_change_month_closures(id),
    comment TEXT,
    CHECK (profit_pool_rub = purchase_tym_rub + sale_tym_rub
                            + purchase_chlb_rub + sale_chlb_rub),
    CHECK (profit_pool_rub = partner_share_rub + skyex_profit_rub),
    CHECK (platform_fee_paid_usdt >= 0),
    CHECK (platform_fee_delta_usdt = platform_fee_accrued_usdt - platform_fee_paid_usdt),
    CHECK (reversal_of_id IS NULL OR NULLIF(BTRIM(comment), '') IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_best_change_active_month_close
    ON best_change_month_closures(chat_id, period_month)
    WHERE status = 'closed' AND reversal_of_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_best_change_month_close_reversal
    ON best_change_month_closures(reversal_of_id)
    WHERE reversal_of_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS best_change_account_moves (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    account_code TEXT NOT NULL CHECK (account_code IN (
        'purchase_tym', 'sale_tym', 'purchase_chlb', 'sale_chlb', 'platform_fee'
    )),
    currency_code TEXT NOT NULL CHECK (currency_code IN ('RUB', 'USDT')),
    amount NUMERIC(38,8) NOT NULL CHECK (amount <> 0),
    balance_after NUMERIC(38,8) NOT NULL,
    deal_id BIGINT REFERENCES deals(id),
    closure_id BIGINT REFERENCES best_change_month_closures(id),
    actor_user_id BIGINT REFERENCES users(id),
    comment TEXT,
    idempotency_key TEXT NOT NULL,
    reversal_of_id BIGINT REFERENCES best_change_account_moves(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (account_code = 'platform_fee' AND currency_code = 'USDT')
        OR (account_code <> 'platform_fee' AND currency_code = 'RUB')
    ),
    CHECK (reversal_of_id IS NULL OR NULLIF(BTRIM(comment), '') IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_best_change_moves_account
    ON best_change_account_moves(chat_id, account_code, id);
CREATE INDEX IF NOT EXISTS idx_best_change_moves_deal
    ON best_change_account_moves(deal_id);
CREATE INDEX IF NOT EXISTS idx_best_change_moves_closure
    ON best_change_account_moves(closure_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_best_change_moves_idempotency
    ON best_change_account_moves(idempotency_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_best_change_moves_reversal
    ON best_change_account_moves(reversal_of_id) WHERE reversal_of_id IS NOT NULL;

CREATE OR REPLACE FUNCTION prevent_best_change_move_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'best_change_account_moves is append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_best_change_moves_append_only ON best_change_account_moves;
CREATE TRIGGER trg_best_change_moves_append_only
BEFORE UPDATE OR DELETE ON best_change_account_moves
FOR EACH ROW
EXECUTE FUNCTION prevent_best_change_move_mutation();

CREATE TABLE IF NOT EXISTS best_change_payments (
    id BIGSERIAL PRIMARY KEY,
    closure_id BIGINT NOT NULL REFERENCES best_change_month_closures(id),
    payment_kind TEXT NOT NULL CHECK (payment_kind IN ('partner', 'coindrop')),
    currency_code TEXT NOT NULL CHECK (currency_code IN ('RUB', 'USDT')),
    amount NUMERIC(38,8) NOT NULL CHECK (amount <> 0),
    payment_reference TEXT NOT NULL CHECK (NULLIF(BTRIM(payment_reference), '') IS NOT NULL),
    actor_user_id BIGINT NOT NULL REFERENCES users(id),
    source_ref TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    reversal_of_id BIGINT REFERENCES best_change_payments(id),
    comment TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (payment_kind = 'partner' AND currency_code = 'RUB')
        OR (payment_kind = 'coindrop' AND currency_code = 'USDT')
    ),
    CHECK (
        (reversal_of_id IS NULL AND amount > 0)
        OR (
            reversal_of_id IS NOT NULL
            AND amount < 0
            AND NULLIF(BTRIM(comment), '') IS NOT NULL
        )
    )
);
CREATE INDEX IF NOT EXISTS idx_best_change_payments_closure
    ON best_change_payments(closure_id, payment_kind, id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_best_change_payment_source
    ON best_change_payments(source_ref);
CREATE UNIQUE INDEX IF NOT EXISTS uq_best_change_payment_reversal
    ON best_change_payments(reversal_of_id)
    WHERE reversal_of_id IS NOT NULL;

CREATE OR REPLACE FUNCTION prevent_best_change_payment_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'best_change_payments is append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_best_change_payments_append_only ON best_change_payments;
CREATE TRIGGER trg_best_change_payments_append_only
BEFORE UPDATE OR DELETE ON best_change_payments
FOR EACH ROW
EXECUTE FUNCTION prevent_best_change_payment_mutation();

CREATE TABLE IF NOT EXISTS best_change_deal_corrections (
    id BIGSERIAL PRIMARY KEY,
    original_deal_id BIGINT NOT NULL REFERENCES deals(id),
    replacement_deal_id BIGINT NOT NULL UNIQUE REFERENCES deals(id),
    actor_user_id BIGINT NOT NULL REFERENCES users(id),
    source_ref TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL UNIQUE,
    reason TEXT NOT NULL CHECK (NULLIF(BTRIM(reason), '') IS NOT NULL),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (original_deal_id)
);
CREATE INDEX IF NOT EXISTS idx_best_change_corrections_original
    ON best_change_deal_corrections(original_deal_id);

CREATE OR REPLACE FUNCTION prevent_best_change_correction_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'best_change_deal_corrections is append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_best_change_corrections_append_only
    ON best_change_deal_corrections;
CREATE TRIGGER trg_best_change_corrections_append_only
BEFORE UPDATE OR DELETE ON best_change_deal_corrections
FOR EACH ROW
EXECUTE FUNCTION prevent_best_change_correction_mutation();

-- История статусов (шаг 5 целевого flow) ----------------------------------------
CREATE TABLE IF NOT EXISTS deal_status_events (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    old_status TEXT,
    new_status TEXT NOT NULL,
    actor_user_id BIGINT REFERENCES users(id),
    payload JSONB NOT NULL DEFAULT '{}',         -- зафиксированный курс, сумма оплаты…
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_deal_status_events_deal ON deal_status_events(deal_id, id);

-- Immutable history of corrections to completed client transfers.
CREATE TABLE IF NOT EXISTS client_transfer_adjustments (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL REFERENCES deals(id),
    source_ref TEXT NOT NULL UNIQUE,
    old_amount NUMERIC(38,8) NOT NULL,
    new_amount NUMERIC(38,8) NOT NULL,
    actor_tg_user_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_client_transfer_adjustments_deal
    ON client_transfer_adjustments(deal_id, id);

-- Маппинг клиент → контрагент с процентами (лист «Контрагенты», правая таблица) --
CREATE TABLE IF NOT EXISTS client_kt_fees (
    id BIGSERIAL PRIMARY KEY,
    client_id BIGINT NOT NULL REFERENCES clients(id),
    counterparty_id BIGINT NOT NULL REFERENCES counterparties(id),
    sale_fee NUMERIC(9,4),                       -- «% с продажи» — КТ-спред на единицу валюты
    purchase_fee NUMERIC(9,4),                   -- «% с покупки»
    UNIQUE (client_id, counterparty_id)
);

-- Кассы фирмы по городам и валютам («Главная»: RUB ЕКБ / Мск Поэты / Члб / …) ----
CREATE TABLE IF NOT EXISTS cash_desks (
    id BIGSERIAL PRIMARY KEY,
    city TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',               -- в городе бывает >1 кассы («Мск Поэты», «Мск BS»)
    currency_code TEXT NOT NULL DEFAULT 'RUB',
    balance NUMERIC(38,8) NOT NULL DEFAULT 0,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    UNIQUE (city, name, currency_code)
);
CREATE TABLE IF NOT EXISTS cash_desk_moves (     -- перемещения между кассами + аудит
    id BIGSERIAL PRIMARY KEY,
    from_desk_id BIGINT REFERENCES cash_desks(id),
    to_desk_id BIGINT REFERENCES cash_desks(id),
    amount NUMERIC(38,8) NOT NULL,
    balance_after_from NUMERIC(38,8),
    balance_after_to NUMERIC(38,8),
    deal_id BIGINT REFERENCES deals(id),
    actor_user_id BIGINT REFERENCES users(id),
    comment TEXT,
    operation_kind TEXT NOT NULL DEFAULT 'transfer' CHECK (operation_kind IN (
        'transfer', 'opening', 'inflow', 'outflow', 'reversal'
    )),
    effective_at DATE NOT NULL DEFAULT CURRENT_DATE,
    idempotency_key TEXT,
    reversal_of_id BIGINT REFERENCES cash_desk_moves(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cash_desk_moves_from ON cash_desk_moves(from_desk_id, id);
CREATE INDEX IF NOT EXISTS idx_cash_desk_moves_to ON cash_desk_moves(to_desk_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_desk_moves_idempotency
    ON cash_desk_moves(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_desk_moves_reversal
    ON cash_desk_moves(reversal_of_id) WHERE reversal_of_id IS NOT NULL;

CREATE OR REPLACE FUNCTION prevent_cash_desk_move_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'cash_desk_moves is append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_cash_desk_moves_append_only ON cash_desk_moves;
CREATE TRIGGER trg_cash_desk_moves_append_only
BEFORE UPDATE OR DELETE ON cash_desk_moves
FOR EACH ROW EXECUTE FUNCTION prevent_cash_desk_move_mutation();

-- Расходы (лист «Расходы»: постоянные + переменные) ------------------------------
CREATE TABLE IF NOT EXISTS expenses (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('fixed','variable')),
    category TEXT NOT NULL,                      -- fixed: категория из справочника; variable: назначение
    city TEXT,
    amount NUMERIC(38,8) NOT NULL,
    currency_code TEXT NOT NULL DEFAULT 'RUB',
    comment TEXT,
    expense_at DATE NOT NULL DEFAULT CURRENT_DATE,
    created_by BIGINT REFERENCES users(id),
    idempotency_key TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_expenses_at ON expenses(expense_at);
CREATE INDEX IF NOT EXISTS idx_expenses_kind_at ON expenses(kind, expense_at);
CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category);
CREATE UNIQUE INDEX IF NOT EXISTS uq_expenses_idempotency
    ON expenses(idempotency_key) WHERE idempotency_key IS NOT NULL;

-- Delivery: explicit manager-to-wallet mapping and atomic posting audit (0041).
CREATE TABLE IF NOT EXISTS delivery_courier_wallets (
    tg_user_id BIGINT PRIMARY KEY,
    client_id BIGINT NOT NULL REFERENCES clients(id),
    updated_by BIGINT NOT NULL REFERENCES users(id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS delivery_postings (
    deal_id BIGINT PRIMARY KEY REFERENCES deals(id),
    courier_client_id BIGINT NOT NULL REFERENCES clients(id),
    amount_rub NUMERIC(38,8) NOT NULL CHECK(amount_rub > 0),
    reward_rub NUMERIC(38,8) NOT NULL CHECK(reward_rub >= 0),
    cash_transaction_id BIGINT NOT NULL UNIQUE REFERENCES transactions(id),
    client_transaction_id BIGINT NOT NULL UNIQUE REFERENCES transactions(id),
    reward_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    expense_id BIGINT UNIQUE REFERENCES expenses(id),
    posted_by BIGINT NOT NULL REFERENCES users(id),
    posted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK ((reward_rub=0 AND reward_transaction_id IS NULL AND expense_id IS NULL)
        OR (reward_rub>0 AND reward_transaction_id IS NOT NULL AND expense_id IS NOT NULL))
);

-- Оборотка: владельцы капитала и вложения (лист «Оборотка») ----------------------
CREATE TABLE IF NOT EXISTS capital_owners (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    monthly_rate NUMERIC(9,4),                   -- историческая ставка из таблицы
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    main_wallet_client_id BIGINT REFERENCES clients(id),
    payout_kind TEXT,
    wallet_binding_version BIGINT NOT NULL DEFAULT 0,
    CONSTRAINT ck_capital_owners_payout_kind CHECK (payout_kind IN ('fixed_interest', 'profit_share')),
    CONSTRAINT ck_capital_owners_wallet_binding_version CHECK (wallet_binding_version >= 0)
);
CREATE TABLE IF NOT EXISTS capital_wallet_binding_history (
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    version BIGINT NOT NULL CHECK (version > 0),
    previous_client_id BIGINT REFERENCES clients(id),
    client_id BIGINT NOT NULL REFERENCES clients(id),
    changed_by_tg_user_id BIGINT NOT NULL CHECK (changed_by_tg_user_id > 0),
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (owner_id, version),
    CHECK (previous_client_id IS DISTINCT FROM client_id)
);
CREATE TABLE IF NOT EXISTS capital_statement_access (
    owner_id BIGINT PRIMARY KEY REFERENCES capital_owners(id),
    telegram_user_id BIGINT CHECK (telegram_user_id > 0),
    version BIGINT NOT NULL CHECK (version > 0),
    confirmed_by_tg_user_id BIGINT NOT NULL CHECK (confirmed_by_tg_user_id > 0),
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_capital_statement_access_telegram_user_id UNIQUE (telegram_user_id)
);
CREATE TABLE IF NOT EXISTS capital_moves (       -- журнал вкладов/выводов (знаковая сумма, как в листе)
    id BIGSERIAL PRIMARY KEY,
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    amount NUMERIC(38,8) NOT NULL,               -- + вклад / − вывод
    move_at DATE NOT NULL DEFAULT CURRENT_DATE,
    comment TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    idempotency_key TEXT,
    currency_code TEXT NOT NULL DEFAULT 'RUB',
    kind TEXT NOT NULL DEFAULT 'legacy',
    manual_rub_rate NUMERIC(38,8),
    rub_rate NUMERIC(38,8) GENERATED ALWAYS AS (
        CASE WHEN currency_code = 'RUB' THEN 1 ELSE manual_rub_rate END
    ) STORED NOT NULL,
    source_ref TEXT,                             -- общий ключ источника для импорта и ручной записи
    wallet_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    actor_tg_user_id BIGINT CHECK (actor_tg_user_id > 0),
    rub_valuation NUMERIC(38,2),
    CONSTRAINT uq_capital_moves_source_ref UNIQUE (source_ref),
    CONSTRAINT ck_capital_moves_source_ref
        CHECK (source_ref = BTRIM(source_ref) AND source_ref <> ''),
    CONSTRAINT ck_capital_moves_currency_rate CHECK (
        (currency_code = 'RUB' AND manual_rub_rate IS NULL)
        OR (currency_code = 'USDT' AND manual_rub_rate IS NOT NULL
            AND manual_rub_rate > 0 AND manual_rub_rate <> 'NaN'::numeric)
    ),
    CONSTRAINT ck_capital_moves_kind CHECK (
        (kind = 'legacy' AND currency_code = 'RUB') OR
        (source_ref IS NOT NULL AND idempotency_key IS NOT NULL AND BTRIM(idempotency_key) <> ''
         AND amount <> 'NaN'::numeric
         AND ((kind = 'deposit' AND amount > 0) OR (kind = 'withdrawal' AND amount < 0)))
    ),
    CONSTRAINT ck_capital_moves_wallet_transfer CHECK (
        wallet_transaction_id IS NULL OR (
            kind IN ('deposit', 'withdrawal') AND actor_tg_user_id IS NOT NULL
            AND source_ref = 'wallet_transaction:' || wallet_transaction_id::text
            AND ((rub_valuation IS NOT NULL) = (currency_code = 'USDT' AND kind = 'deposit'))
        )
    ),
    CONSTRAINT ck_capital_moves_rub_valuation CHECK (
        rub_valuation IS NULL OR (
            currency_code = 'USDT' AND kind = 'deposit'
            AND rub_valuation >= 0 AND rub_valuation <> 'NaN'::numeric
        )
    )
);
CREATE INDEX IF NOT EXISTS idx_capital_moves_owner ON capital_moves(owner_id, move_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_capital_moves_idempotency
    ON capital_moves(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS capital_wallet_transfer_previews (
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
    capital_reserved_before NUMERIC NOT NULL DEFAULT 0 CHECK (capital_reserved_before >= 0),
    CONSTRAINT ck_capital_wallet_transfer_previews_currency_rate CHECK (
        (currency_code = 'RUB' AND manual_rub_rate IS NULL)
        OR (currency_code = 'USDT' AND manual_rub_rate IS NOT NULL
            AND manual_rub_rate > 0 AND manual_rub_rate <> 'NaN'::numeric)
    )
);
CREATE TABLE IF NOT EXISTS capital_payouts (     -- фактические выплаты владельцам (правая табличка листа)
    id BIGSERIAL PRIMARY KEY,
    owner_id BIGINT NOT NULL REFERENCES capital_owners(id),
    period DATE NOT NULL,                        -- месяц выплаты (1-е число)
    accrued NUMERIC(38,8) NOT NULL,              -- начислено = вклад × ставка
    paid NUMERIC(38,8) NOT NULL DEFAULT 0,       -- фактически выплачено
    kind TEXT NOT NULL DEFAULT 'legacy',
    principal_currency_code TEXT NOT NULL DEFAULT 'RUB',
    payout_currency_code TEXT NOT NULL DEFAULT 'RUB',
    CONSTRAINT uq_capital_payouts_owner_period_kind_currency
        UNIQUE (owner_id, period, kind, principal_currency_code),
    CONSTRAINT ck_capital_payouts_currency CHECK (
        principal_currency_code IN ('RUB', 'USDT') AND payout_currency_code IN ('RUB', 'USDT')
    ),
    CONSTRAINT ck_capital_payouts_kind CHECK (
        (kind = 'legacy' AND principal_currency_code = 'RUB' AND payout_currency_code = 'RUB')
        OR (kind = 'fixed_interest' AND EXTRACT(DAY FROM period) = 1)
    )
);

CREATE OR REPLACE VIEW capital_owner_balances AS
SELECT owner_id, currency_code, SUM(amount) AS balance
FROM capital_moves
GROUP BY owner_id, currency_code;

CREATE OR REPLACE VIEW capital_balances AS
SELECT currency_code, SUM(balance) AS balance
FROM capital_owner_balances
GROUP BY currency_code;

-- Валютная позиция фирмы (ядро модели, спека 4.2) --------------------------------
-- Средневзвешенная себестоимость: покупка увеличивает qty и rub_cost, продажа
-- списывает по среднему курсу. Позиция/средний курс = последняя строка по валюте
-- (та же конструкция, что transactions.balance_after), НЕ пересчёт истории.
CREATE TABLE IF NOT EXISTS firm_position_moves (
    id BIGSERIAL PRIMARY KEY,
    currency_code TEXT NOT NULL,                 -- USDT, EUR, USD_BL, USD_WH
    deal_id BIGINT REFERENCES deals(id),
    deal_leg_id BIGINT REFERENCES deal_legs(id),
    kind TEXT NOT NULL CHECK (kind IN (
        'opening','purchase','sale','adjust','reversal','profit_capitalization'
    )),
    qty NUMERIC(38,8) NOT NULL,                  -- + покупка / − продажа (знаковая)
    rub_amount NUMERIC(38,8) NOT NULL,           -- рублёвая стоимость движения (знаковая)
    qty_after NUMERIC(38,8) NOT NULL CHECK (qty_after >= 0),
    rub_cost_after NUMERIC(38,8) NOT NULL CHECK (rub_cost_after >= 0),
    entry_rate NUMERIC(38,8),
    effective_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by BIGINT REFERENCES users(id),
    idempotency_key TEXT NOT NULL,
    reversal_of_id BIGINT REFERENCES firm_position_moves(id),
    reason TEXT,
    CHECK (kind <> 'adjust' OR NULLIF(BTRIM(reason), '') IS NOT NULL),
    CHECK (
        kind <> 'reversal'
        OR (reversal_of_id IS NOT NULL AND NULLIF(BTRIM(reason), '') IS NOT NULL)
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_firm_position_moves_cur ON firm_position_moves(currency_code, id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_firm_position_moves_idempotency
    ON firm_position_moves(idempotency_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_firm_position_moves_reversal
    ON firm_position_moves(reversal_of_id) WHERE reversal_of_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_firm_position_moves_deal_leg
    ON firm_position_moves(deal_leg_id) WHERE deal_leg_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_firm_position_moves_effective_at
    ON firm_position_moves(effective_at);

CREATE OR REPLACE FUNCTION prevent_firm_position_move_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'firm_position_moves is append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_firm_position_moves_append_only ON firm_position_moves;
CREATE TRIGGER trg_firm_position_moves_append_only
BEFORE UPDATE OR DELETE ON firm_position_moves
FOR EACH ROW
EXECUTE FUNCTION prevent_firm_position_move_mutation();

-- Фактические остатки кошельков по валютам («Разрыв USDT» на Главной считается
-- от руками вбитого факта; для USDT позже — из payment_watch/Tronscan) -----------
CREATE TABLE IF NOT EXISTS firm_wallet_facts (
    currency_code TEXT PRIMARY KEY,
    actual_qty NUMERIC(38,8) NOT NULL,
    comment TEXT,
    updated_by BIGINT REFERENCES users(id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Внутренние балансы SkyEx («Балансы SkyEx» на Главной: займы, сберегательный
-- фонд, технические разрывы и инвестиционные корректировки). Балансы сотрудников
-- ведутся в client_accounts и здесь не дублируются. Это НЕ клиенты и НЕ кассы. ---
CREATE TABLE IF NOT EXISTS internal_accounts (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'employee'
        CHECK (kind IN ('employee','partner','owner_pledge','tech')),  -- tech = разрывы/фиксации
    currency_code TEXT NOT NULL DEFAULT 'RUB'
        CHECK (currency_code IN ('RUB','EUR','USDT','USD_BL','USD_WH')),
    balance NUMERIC(38,8) NOT NULL DEFAULT 0,    -- сумма в currency_code, знаковая
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE INDEX IF NOT EXISTS idx_internal_accounts_active_currency
    ON internal_accounts(currency_code) WHERE is_active;
CREATE TABLE IF NOT EXISTS internal_account_moves (
    id BIGSERIAL PRIMARY KEY,
    account_id BIGINT NOT NULL REFERENCES internal_accounts(id),
    amount NUMERIC(38,8) NOT NULL,
    balance_after NUMERIC(38,8) NOT NULL,
    deal_id BIGINT REFERENCES deals(id),
    actor_user_id BIGINT REFERENCES users(id),
    comment TEXT,
    idempotency_key TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_internal_account_moves_acc ON internal_account_moves(account_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_internal_account_moves_idempotency
    ON internal_account_moves(idempotency_key) WHERE idempotency_key IS NOT NULL;

-- Посещаемость (лист «Посещаемость»: сотрудники × дни + переработки) --------------
CREATE TABLE IF NOT EXISTS attendance (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id),
    work_date DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'work'          -- Рабочий день / Пропуск / Полёт / Дистант
        CHECK (status IN ('work','absent','flight','remote')),
    overtime_hours NUMERIC(5,2) NOT NULL DEFAULT 0,
    UNIQUE (user_id, work_date)
);

-- Комментарии в карточке клиента (из CRM.pdf) -------------------------------------
CREATE TABLE IF NOT EXISTS client_comments (
    id BIGSERIAL PRIMARY KEY,
    client_id BIGINT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    author_user_id BIGINT REFERENCES users(id),
    text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_client_comments_client
    ON client_comments(client_id, id) WHERE deleted_at IS NULL;

-- Outbox для Telegram (спека 2.2) --------------------------------------------------
CREATE TABLE IF NOT EXISTS deal_status_messages (
    deal_id BIGINT NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (deal_id, chat_id)
);

CREATE TABLE IF NOT EXISTS tg_outbox (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL,                          -- 'edit_request_card' | 'notify_client' | ...
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','processing','sent','failed')),
    attempts INT NOT NULL DEFAULT 0,
    dedup_key TEXT,
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    locked_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tg_outbox_dedup_key
    ON tg_outbox(dedup_key) WHERE dedup_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tg_outbox_pending
    ON tg_outbox(available_at, id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_tg_outbox_processing
    ON tg_outbox(locked_at, id) WHERE status = 'processing';

-- Справочники (лист «Данные»: города, категории расходов, курьеры, виды
-- перестановок, валюты позиций) — редактируются в админке -------------------------
CREATE TABLE IF NOT EXISTS ref_values (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL,       -- 'city' | 'expense_category' | 'courier' | 'transfer_kind' | 'position_currency'
    value TEXT NOT NULL,
    position INT NOT NULL DEFAULT 0,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    UNIQUE (kind, value)
);

-- Типизированные представления над deals для статистик ----------------------------
-- (все расчёты листов «Статистика»/«стата»/«Прибыль»/«Контрагенты» идут через них)
CREATE OR REPLACE VIEW crm_sales AS
SELECT d.id,
       d.deal_no,
       d.deal_at,
       btrim(d.city) AS city,
       d.client_id,
       d.counterparty_id,
       d.status,
       upper(btrim(d.body->>'currency'))  AS currency_code,
       (d.body->>'qty')::numeric          AS qty,          -- «Кол-во»
       (d.body->>'entry_rate')::numeric   AS entry_rate,   -- «Вход»
       (d.body->>'exit_rate')::numeric    AS exit_rate,    -- «Выход»
       (d.body->>'buy_amount')::numeric   AS buy_amount,   -- «Сумма покупки» = вход×кол-во
       (d.body->>'sale_amount')::numeric  AS sale_amount,  -- «Сумма продажи» = выход×кол-во
       (d.body->>'kt_spread')::numeric    AS kt_spread,    -- «КТ Спред»
       (d.body->>'kt_amount')::numeric    AS kt_amount,    -- «КТ Сумма» = КТ-спред×кол-во
       d.profit,                                           -- «Прибыль» = продажа−покупка
       (d.body->>'our_profit')::numeric   AS our_profit    -- «наша прибыль» = прибыль−КТ-сумма
FROM deals d
WHERE d.deal_type = 'sale' AND d.status = 'done';

CREATE OR REPLACE VIEW crm_purchases AS
SELECT d.id,
       d.deal_no,
       d.deal_at,
       btrim(d.city) AS city,
       d.client_id,
       d.counterparty_id,
       d.status,
       upper(btrim(d.body->>'currency')) AS currency_code,
       (d.body->>'qty')::numeric         AS qty,           -- «Сумма» (кол-во валюты)
       (d.body->>'rate')::numeric        AS rate,          -- «Курс»
       (d.body->>'rub_amount')::numeric  AS rub_amount,    -- «В рубле» = сумма×курс
       d.body->>'seller'                 AS seller
FROM deals d
WHERE d.deal_type = 'purchase' AND d.status = 'done';

-- Accounting registries and operational journals --------------------------------
CREATE TABLE IF NOT EXISTS cash_chat_registry (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL UNIQUE,
    client_id BIGINT NOT NULL UNIQUE REFERENCES clients(id),
    city TEXT NOT NULL CHECK (NULLIF(BTRIM(city), '') IS NOT NULL),
    location_name TEXT NOT NULL CHECK (NULLIF(BTRIM(location_name), '') IS NOT NULL),
    cash_currency_codes TEXT[] CHECK (
        cash_currency_codes IS NULL
        OR (
            CARDINALITY(cash_currency_codes) > 0
            AND ARRAY_POSITION(cash_currency_codes, NULL) IS NULL
            AND cash_currency_codes::text = UPPER(cash_currency_codes::text)
        )
    ),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by BIGINT REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deactivated_at TIMESTAMPTZ,
    CHECK ((is_active AND deactivated_at IS NULL) OR (NOT is_active AND deactivated_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_chat_registry_active_full_city
    ON cash_chat_registry(LOWER(BTRIM(city)))
    WHERE is_active AND cash_currency_codes IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_chat_registry_active_location
    ON cash_chat_registry(LOWER(BTRIM(city)), LOWER(BTRIM(location_name)))
    WHERE is_active;
CREATE INDEX IF NOT EXISTS idx_cash_chat_registry_active_client
    ON cash_chat_registry(client_id) WHERE is_active;

CREATE TABLE IF NOT EXISTS firm_wallet_addresses (
    id BIGSERIAL PRIMARY KEY,
    network TEXT NOT NULL CHECK (NULLIF(BTRIM(network), '') IS NOT NULL),
    address TEXT NOT NULL CHECK (NULLIF(BTRIM(address), '') IS NOT NULL),
    active_from TIMESTAMPTZ NOT NULL,
    active_to TIMESTAMPTZ,
    reason TEXT NOT NULL CHECK (NULLIF(BTRIM(reason), '') IS NOT NULL),
    created_by BIGINT REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (network, address),
    CHECK (active_to IS NULL OR active_to > active_from)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_firm_wallet_addresses_active_network
    ON firm_wallet_addresses(UPPER(BTRIM(network))) WHERE active_to IS NULL;

CREATE TABLE IF NOT EXISTS firm_wallet_fact_snapshots (
    id BIGSERIAL PRIMARY KEY,
    currency_code TEXT NOT NULL CHECK (
        currency_code = UPPER(BTRIM(currency_code))
        AND currency_code IN ('EUR', 'USDT', 'USD_BL', 'USD_WH')
    ),
    address_id BIGINT REFERENCES firm_wallet_addresses(id),
    actual_qty NUMERIC(38,8) NOT NULL CHECK (actual_qty >= 0),
    observed_at TIMESTAMPTZ NOT NULL,
    source TEXT NOT NULL CHECK (
        source IN ('manual', 'payment_watch', 'tronscan', 'cash_chat_ledger', 'import')
    ),
    actor_user_id BIGINT REFERENCES users(id),
    comment TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_firm_wallet_fact_snapshots_latest
    ON firm_wallet_fact_snapshots(currency_code, observed_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_firm_wallet_fact_snapshots_address
    ON firm_wallet_fact_snapshots(address_id, observed_at DESC) WHERE address_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS deal_settlements (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL REFERENCES deals(id),
    payment_event_id BIGINT REFERENCES payment_watch_events(id),
    direction TEXT NOT NULL CHECK (direction IN ('incoming', 'outgoing')),
    currency_code TEXT NOT NULL CHECK (NULLIF(BTRIM(currency_code), '') IS NOT NULL),
    expected_qty NUMERIC(38,8) NOT NULL CHECK (expected_qty > 0),
    actual_qty NUMERIC(38,8) NOT NULL CHECK (actual_qty > 0),
    delta_qty NUMERIC(38,8) GENERATED ALWAYS AS (actual_qty - expected_qty) STORED,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    review_status TEXT NOT NULL CHECK (review_status IN ('matched', 'needs_review', 'resolved')),
    resolution TEXT CHECK (resolution IN ('accept_actual', 'amend_unposted', 'cancel_and_recreate')),
    resolved_by BIGINT REFERENCES users(id),
    resolved_at TIMESTAMPTZ,
    comment TEXT,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (review_status = 'matched' AND delta_qty = 0 AND resolution IS NULL
            AND resolved_by IS NULL AND resolved_at IS NULL)
        OR (review_status = 'needs_review' AND delta_qty <> 0 AND resolution IS NULL
            AND resolved_by IS NULL AND resolved_at IS NULL)
        OR (review_status = 'resolved' AND resolution IS NOT NULL
            AND resolved_by IS NOT NULL AND resolved_at IS NOT NULL)
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_deal_settlements_payment_event
    ON deal_settlements(payment_event_id) WHERE payment_event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_deal_settlements_deal
    ON deal_settlements(deal_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_deal_settlements_review
    ON deal_settlements(created_at) WHERE review_status = 'needs_review';

CREATE TABLE IF NOT EXISTS usdt_fulfillment_queue (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL REFERENCES deals(id),
    request_kind TEXT NOT NULL CHECK (request_kind IN ('sale', 'client_withdrawal')),
    qty NUMERIC(38,8) NOT NULL CHECK (qty > 0),
    sequence_no BIGINT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (
        status IN ('queued', 'executing', 'completed', 'canceled')
    ),
    created_by BIGINT REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reordered_at TIMESTAMPTZ,
    reordered_by BIGINT REFERENCES users(id),
    payment_watch_id BIGINT UNIQUE REFERENCES payment_watches(id),
    payment_event_id BIGINT UNIQUE REFERENCES payment_watch_events(id),
    position_move_id BIGINT UNIQUE REFERENCES firm_position_moves(id),
    completed_by BIGINT REFERENCES users(id),
    wallet_source TEXT CHECK (wallet_source IN ('firm_wallet', 'external')),
    completed_at TIMESTAMPTZ,
    cancel_reason TEXT,
    CHECK ((reordered_at IS NULL) = (reordered_by IS NULL)),
    CHECK ((status = 'completed') = (completed_at IS NOT NULL)),
    CHECK (status <> 'completed' OR payment_event_id IS NOT NULL),
    CHECK (status <> 'canceled' OR NULLIF(BTRIM(cancel_reason), '') IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_usdt_fulfillment_queue_active_deal
    ON usdt_fulfillment_queue(deal_id) WHERE status IN ('queued', 'executing');
CREATE INDEX IF NOT EXISTS idx_usdt_fulfillment_queue_order
    ON usdt_fulfillment_queue(sequence_no) WHERE status IN ('queued', 'executing');

CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_deals_request_id
    ON deals ((body->>'req_id'))
    WHERE source_kind = 'cash' AND NULLIF(BTRIM(body->>'req_id'), '') IS NOT NULL;

CREATE TABLE IF NOT EXISTS cash_settlements (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL UNIQUE REFERENCES deals(id),
    request_id TEXT NOT NULL UNIQUE,
    request_kind TEXT NOT NULL CHECK (request_kind IN ('dep', 'wd')),
    city TEXT NOT NULL CHECK (NULLIF(BTRIM(city), '') IS NOT NULL),
    currency_code TEXT NOT NULL CHECK (currency_code = UPPER(BTRIM(currency_code))),
    expected_qty NUMERIC(38,8) NOT NULL CHECK (expected_qty > 0),
    actual_qty NUMERIC(38,8) NOT NULL CHECK (actual_qty > 0),
    command_chat_id BIGINT NOT NULL,
    command_message_id BIGINT NOT NULL,
    cash_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    vault_transfer_id BIGINT UNIQUE REFERENCES cash_vault_transfers(id),
    client_transaction_id BIGINT UNIQUE REFERENCES transactions(id),
    position_move_id BIGINT UNIQUE REFERENCES firm_position_moves(id),
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    settled_by_tg_user_id BIGINT,
    settled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (command_chat_id, command_message_id),
    CONSTRAINT ck_cash_settlement_source CHECK (
        num_nonnulls(cash_transaction_id, vault_transfer_id) = 1
        AND (vault_transfer_id IS NULL OR currency_code = 'RUB')
    )
);

CREATE TABLE IF NOT EXISTS profit_usdt_accruals (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL REFERENCES deals(id),
    qty NUMERIC(38,8) NOT NULL CHECK (qty > 0 OR capitalization_status = 'cash_only'),
    valuation_rate NUMERIC(38,8),
    rub_value NUMERIC(38,8),
    quote_source TEXT,
    quote_observed_at TIMESTAMPTZ,
    valuation_actor_id BIGINT REFERENCES users(id),
    valuation_reason TEXT,
    capitalization_status TEXT NOT NULL DEFAULT 'pending' CHECK (
        capitalization_status IN ('pending', 'capitalized', 'cash_only')
    ),
    capitalized_at TIMESTAMPTZ,
    capitalization_move_id BIGINT REFERENCES firm_position_moves(id),
    settlement_status TEXT NOT NULL DEFAULT 'in_transit' CHECK (
        settlement_status IN ('in_transit', 'received')
    ),
    received_at TIMESTAMPTZ,
    payment_event_id BIGINT UNIQUE REFERENCES payment_watch_events(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (valuation_rate IS NULL AND rub_value IS NULL AND quote_source IS NULL
            AND quote_observed_at IS NULL AND valuation_actor_id IS NULL
            AND valuation_reason IS NULL)
        OR (valuation_rate > 0 AND rub_value IS NOT NULL
            AND NULLIF(BTRIM(quote_source), '') IS NOT NULL
            AND quote_observed_at IS NOT NULL
            AND (
                quote_source <> 'manual'
                OR (valuation_actor_id IS NOT NULL
                    AND NULLIF(BTRIM(valuation_reason), '') IS NOT NULL)
            ))
    ),
    CHECK (
        (capitalization_status IN ('pending', 'cash_only') AND capitalized_at IS NULL
            AND capitalization_move_id IS NULL)
        OR (capitalization_status = 'capitalized' AND valuation_rate IS NOT NULL
            AND capitalized_at IS NOT NULL AND capitalization_move_id IS NOT NULL)
    ),
    CHECK (
        (settlement_status = 'in_transit' AND received_at IS NULL)
        OR (settlement_status = 'received' AND received_at IS NOT NULL)
    ),
    CHECK (capitalization_status <> 'cash_only' OR settlement_status = 'received')
);
CREATE INDEX IF NOT EXISTS idx_profit_usdt_accruals_pending
    ON profit_usdt_accruals(created_at, id) WHERE capitalization_status = 'pending';
CREATE INDEX IF NOT EXISTS idx_profit_usdt_accruals_in_transit
    ON profit_usdt_accruals(created_at, id) WHERE settlement_status = 'in_transit';
CREATE INDEX IF NOT EXISTS idx_profit_usdt_accruals_capitalization_move
    ON profit_usdt_accruals(capitalization_move_id)
    WHERE capitalization_move_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS partner_transfer_watches (
    id BIGSERIAL PRIMARY KEY,
    purchase_deal_id BIGINT NOT NULL REFERENCES deals(id),
    sale_deal_id BIGINT NOT NULL REFERENCES deals(id),
    network TEXT NOT NULL CHECK (NULLIF(BTRIM(network), '') IS NOT NULL),
    from_address TEXT NOT NULL CHECK (NULLIF(BTRIM(from_address), '') IS NOT NULL),
    to_address TEXT NOT NULL CHECK (NULLIF(BTRIM(to_address), '') IS NOT NULL),
    expected_qty NUMERIC(38,8) NOT NULL CHECK (expected_qty > 0),
    actual_qty NUMERIC(38,8),
    status TEXT NOT NULL DEFAULT 'watching' CHECK (
        status IN ('watching', 'matched', 'needs_review', 'stopped')
    ),
    tx_hash TEXT,
    event_index INTEGER,
    confirmed_at TIMESTAMPTZ,
    created_by BIGINT REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    stopped_at TIMESTAMPTZ,
    stop_reason TEXT,
    idempotency_key TEXT NOT NULL UNIQUE,
    CHECK ((tx_hash IS NULL) = (event_index IS NULL)),
    CHECK ((tx_hash IS NULL) = (confirmed_at IS NULL)),
    CHECK (actual_qty IS NULL OR actual_qty > 0),
    CHECK (status = 'watching' OR status = 'stopped' OR tx_hash IS NOT NULL),
    CHECK (status NOT IN ('matched', 'needs_review') OR actual_qty IS NOT NULL),
    CHECK (status <> 'stopped' OR (
        stopped_at IS NOT NULL AND NULLIF(BTRIM(stop_reason), '') IS NOT NULL
    ))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_partner_transfer_watches_event
    ON partner_transfer_watches(UPPER(BTRIM(network)), LOWER(BTRIM(tx_hash)), event_index)
    WHERE tx_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_partner_transfer_watches_active_sale
    ON partner_transfer_watches(sale_deal_id) WHERE status = 'watching';

CREATE TABLE IF NOT EXISTS partner_purchase_allocations (
    id BIGSERIAL PRIMARY KEY,
    purchase_deal_id BIGINT NOT NULL REFERENCES deals(id),
    sale_deal_id BIGINT REFERENCES deals(id),
    destination_kind TEXT NOT NULL CHECK (destination_kind IN ('firm_wallet', 'client_direct')),
    qty NUMERIC(38,8) NOT NULL CHECK (qty > 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'settled', 'reversed')),
    transfer_watch_id BIGINT REFERENCES partner_transfer_watches(id),
    position_move_id BIGINT UNIQUE REFERENCES firm_position_moves(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_by BIGINT REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    settled_at TIMESTAMPTZ,
    reversed_at TIMESTAMPTZ,
    reversal_reason TEXT,
    CHECK (
        (destination_kind = 'firm_wallet' AND sale_deal_id IS NULL
            AND transfer_watch_id IS NULL)
        OR (destination_kind = 'client_direct' AND sale_deal_id IS NOT NULL
            AND transfer_watch_id IS NOT NULL AND position_move_id IS NULL)
    ),
    CHECK (status <> 'settled' OR settled_at IS NOT NULL),
    CHECK (status <> 'active' OR (settled_at IS NULL AND reversed_at IS NULL)),
    CHECK (status <> 'reversed' OR (
        reversed_at IS NOT NULL AND NULLIF(BTRIM(reversal_reason), '') IS NOT NULL
    ))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_partner_purchase_allocations_active_sale
    ON partner_purchase_allocations(sale_deal_id)
    WHERE sale_deal_id IS NOT NULL AND status = 'active';
CREATE INDEX IF NOT EXISTS idx_partner_purchase_allocations_purchase
    ON partner_purchase_allocations(purchase_deal_id, created_at, id);

CREATE OR REPLACE FUNCTION prevent_accounting_snapshot_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'firm_wallet_fact_snapshots is append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_firm_wallet_fact_snapshots_append_only
    ON firm_wallet_fact_snapshots;
CREATE TRIGGER trg_firm_wallet_fact_snapshots_append_only
BEFORE UPDATE OR DELETE ON firm_wallet_fact_snapshots
FOR EACH ROW EXECUTE FUNCTION prevent_accounting_snapshot_mutation();

CREATE TABLE IF NOT EXISTS accounting_import_runs (
    id BIGSERIAL PRIMARY KEY,
    source_name TEXT NOT NULL CHECK (NULLIF(BTRIM(source_name), '') IS NOT NULL),
    manifest_checksum TEXT NOT NULL CHECK (NULLIF(BTRIM(manifest_checksum), '') IS NOT NULL),
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    checkpoint INTEGER NOT NULL DEFAULT 0 CHECK (checkpoint >= 0),
    record_count INTEGER NOT NULL CHECK (record_count >= 0),
    strategy JSONB NOT NULL DEFAULT '{}'::jsonb,
    control_totals JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_kind TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source_name, manifest_checksum),
    CHECK ((status = 'completed') = (completed_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS accounting_import_records (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES accounting_import_runs(id),
    source_name TEXT NOT NULL,
    entity_kind TEXT NOT NULL,
    source_key TEXT NOT NULL,
    payload_checksum TEXT NOT NULL,
    sequence_no INTEGER NOT NULL CHECK (sequence_no > 0),
    target_table TEXT NOT NULL,
    target_id BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source_name, entity_kind, source_key),
    UNIQUE (run_id, sequence_no)
);

CREATE TABLE IF NOT EXISTS dashboard_shadow_reports (
    id BIGSERIAL PRIMARY KEY,
    business_date DATE NOT NULL,
    primary_source TEXT NOT NULL CHECK (primary_source IN ('sheets', 'postgres')),
    status TEXT NOT NULL CHECK (status IN ('matched', 'mismatched')),
    compared_fields INTEGER NOT NULL CHECK (compared_fields >= 0),
    mismatch_count INTEGER NOT NULL CHECK (mismatch_count >= 0),
    absolute_tolerance NUMERIC(38,8) NOT NULL CHECK (absolute_tolerance >= 0),
    relative_tolerance NUMERIC(38,8) NOT NULL CHECK (relative_tolerance >= 0),
    diagnostics JSONB NOT NULL DEFAULT '[]'::jsonb,
    sheets_data_as_of TIMESTAMPTZ NOT NULL,
    db_data_as_of TIMESTAMPTZ NOT NULL,
    report_fingerprint TEXT NOT NULL
        CHECK (report_fingerprint ~ '^[0-9a-f]{32}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_dashboard_shadow_reports_date
    ON dashboard_shadow_reports(business_date, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dashboard_shadow_reports_content
    ON dashboard_shadow_reports(business_date, primary_source, report_fingerprint);

-- Telegram message archive ---------------------------------------------------
CREATE TABLE IF NOT EXISTS message_archive_chats (
    id BIGSERIAL PRIMARY KEY,
    telegram_chat_id BIGINT,
    desktop_chat_id BIGINT,
    chat_type TEXT NOT NULL,
    current_title TEXT NOT NULL,
    username TEXT,
    is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    first_message_at TIMESTAMPTZ,
    last_message_at TIMESTAMPTZ,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_message_archive_chats_telegram
    ON message_archive_chats(telegram_chat_id) WHERE telegram_chat_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_message_archive_chats_desktop
    ON message_archive_chats(desktop_chat_id) WHERE desktop_chat_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_message_archive_chats_title
    ON message_archive_chats(LOWER(current_title));

CREATE TABLE IF NOT EXISTS message_archive_chat_names (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL REFERENCES message_archive_chats(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    valid_from TIMESTAMPTZ,
    valid_to TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (chat_id, normalized_name)
);
CREATE INDEX IF NOT EXISTS ix_message_archive_chat_names_normalized
    ON message_archive_chat_names(normalized_name);

CREATE TABLE IF NOT EXISTS message_archive_authors (
    id BIGSERIAL PRIMARY KEY,
    telegram_user_id BIGINT,
    desktop_source_key TEXT,
    display_name TEXT NOT NULL,
    username TEXT,
    is_bot BOOLEAN NOT NULL DEFAULT FALSE,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_message_archive_authors_telegram
    ON message_archive_authors(telegram_user_id) WHERE telegram_user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_message_archive_authors_desktop
    ON message_archive_authors(desktop_source_key) WHERE desktop_source_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS message_archive_messages (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL REFERENCES message_archive_chats(id) ON DELETE CASCADE,
    telegram_message_id BIGINT NOT NULL,
    author_id BIGINT REFERENCES message_archive_authors(id) ON DELETE SET NULL,
    message_type TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound', 'imported')),
    sent_at TIMESTAMPTZ NOT NULL,
    edited_at TIMESTAMPTZ,
    reply_to_message_id BIGINT,
    media_group_id TEXT,
    text_plain TEXT,
    text_entities JSONB NOT NULL DEFAULT '[]'::jsonb,
    forward_info JSONB,
    raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    source TEXT NOT NULL CHECK (source IN ('bot_api', 'telegram_desktop')),
    revision_no INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (chat_id, telegram_message_id)
);
CREATE INDEX IF NOT EXISTS ix_message_archive_messages_chat_time
    ON message_archive_messages(chat_id, sent_at, telegram_message_id);
CREATE INDEX IF NOT EXISTS ix_message_archive_messages_chat_author_time
    ON message_archive_messages(chat_id, author_id, sent_at);

CREATE TABLE IF NOT EXISTS message_archive_revisions (
    id BIGSERIAL PRIMARY KEY,
    message_id BIGINT NOT NULL REFERENCES message_archive_messages(id) ON DELETE CASCADE,
    revision_no INTEGER NOT NULL,
    text_plain TEXT,
    text_entities JSONB NOT NULL DEFAULT '[]'::jsonb,
    edited_at TIMESTAMPTZ NOT NULL,
    raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    content_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (message_id, revision_no),
    UNIQUE (message_id, content_hash)
);

CREATE TABLE IF NOT EXISTS message_archive_attachments (
    id BIGSERIAL PRIMARY KEY,
    message_id BIGINT NOT NULL REFERENCES message_archive_messages(id) ON DELETE CASCADE,
    attachment_type TEXT NOT NULL,
    ordinal SMALLINT NOT NULL DEFAULT 0,
    telegram_file_id TEXT,
    telegram_file_unique_id TEXT,
    mime_type TEXT,
    original_name TEXT,
    file_size BIGINT,
    duration_seconds INTEGER,
    width INTEGER,
    height INTEGER,
    storage_key TEXT,
    sha256 TEXT,
    download_status TEXT NOT NULL DEFAULT 'skipped'
        CHECK (download_status IN ('pending', 'ready', 'skipped', 'failed', 'unavailable')),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    download_attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (message_id, attachment_type, ordinal)
);
CREATE INDEX IF NOT EXISTS ix_message_archive_attachments_download
    ON message_archive_attachments(download_status, id)
    WHERE download_status IN ('pending', 'failed');
CREATE INDEX IF NOT EXISTS ix_message_archive_attachments_sha256
    ON message_archive_attachments(sha256) WHERE sha256 IS NOT NULL;

CREATE TABLE IF NOT EXISTS message_archive_imports (
    id BIGSERIAL PRIMARY KEY,
    source_path TEXT NOT NULL,
    source_checksum TEXT,
    dry_run BOOLEAN NOT NULL,
    status TEXT NOT NULL,
    chats_found INTEGER NOT NULL DEFAULT 0,
    messages_created INTEGER NOT NULL DEFAULT 0,
    messages_updated INTEGER NOT NULL DEFAULT 0,
    messages_skipped INTEGER NOT NULL DEFAULT 0,
    files_missing INTEGER NOT NULL DEFAULT 0,
    summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    error TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS message_archive_exports (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL REFERENCES message_archive_chats(id) ON DELETE RESTRICT,
    requested_by_user_id BIGINT NOT NULL,
    requested_in_chat_id BIGINT NOT NULL,
    status TEXT NOT NULL,
    message_count BIGINT NOT NULL DEFAULT 0,
    part_count INTEGER NOT NULL DEFAULT 0,
    total_size BIGINT NOT NULL DEFAULT 0,
    telegram_result_message_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    error TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);

-- Прямой маршрут капитала ------------------------------------------------------
CREATE TABLE IF NOT EXISTS capital_direct_facts (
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

CREATE TABLE IF NOT EXISTS capital_direct_operations (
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
CREATE INDEX IF NOT EXISTS idx_capital_direct_active_reservations ON capital_direct_operations(owner_id, currency_code)
    WHERE kind = 'withdrawal' AND state IN ('reserved', 'review');

CREATE TABLE IF NOT EXISTS capital_direct_fact_claims (
    fact_ref TEXT PRIMARY KEY REFERENCES capital_direct_facts(source_ref),
    operation_id UUID NOT NULL REFERENCES capital_direct_operations(id)
);

CREATE TABLE IF NOT EXISTS capital_direct_operation_events (
    id BIGSERIAL PRIMARY KEY,
    operation_id UUID NOT NULL REFERENCES capital_direct_operations(id),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'review', 'posted', 'cancelled')),
    fact_ref TEXT REFERENCES capital_direct_facts(source_ref),
    actor_tg_user_id BIGINT NOT NULL CHECK (actor_tg_user_id > 0),
    reason TEXT CHECK (BTRIM(reason) <> ''),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_capital_direct_operation_events ON capital_direct_operation_events(operation_id, id);

-- Предпросмотры выплат по капиталу ------------------------------------------
CREATE TABLE IF NOT EXISTS capital_interest_policy (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    timezone TEXT NOT NULL CHECK (BTRIM(timezone) <> ''),
    day_start TIME NOT NULL,
    deposits_effective TEXT NOT NULL CHECK (deposits_effective IN ('same_day', 'next_day')),
    withdrawals_effective TEXT NOT NULL CHECK (withdrawals_effective IN ('same_day', 'next_day')),
    rounding TEXT NOT NULL CHECK (rounding IN ('total_half_up', 'total_down')),
    approved_by_tg_user_id BIGINT NOT NULL CHECK (approved_by_tg_user_id > 0),
    approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS capital_interest_terms (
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
CREATE INDEX IF NOT EXISTS idx_capital_interest_terms_history ON capital_interest_terms(owner_id, principal_currency_code, effective_from, id);

CREATE TABLE IF NOT EXISTS capital_split_settings (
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

CREATE TABLE IF NOT EXISTS capital_payout_previews (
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
CREATE UNIQUE INDEX IF NOT EXISTS uq_capital_fixed_payout_preview_active
    ON capital_payout_previews(owner_id, period, principal_currency_code)
    WHERE kind = 'fixed_interest' AND superseded_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_capital_split_payout_preview_active
    ON capital_payout_previews(period) WHERE kind = 'profit_share' AND superseded_at IS NULL;

-- Проведённые выплаты и корректировки капитала -----------------------------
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

CREATE TABLE IF NOT EXISTS capital_profit_distributions (
    period DATE PRIMARY KEY CHECK (EXTRACT(DAY FROM period) = 1),
    currency_code TEXT NOT NULL CHECK (currency_code IN ('RUB', 'USDT')),
    total NUMERIC(38,8) NOT NULL CHECK (total >= 0 AND total <> 'NaN'::numeric),
    initial_preview_id UUID NOT NULL UNIQUE REFERENCES capital_payout_previews(id)
);

CREATE TABLE IF NOT EXISTS capital_profit_shares (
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
CREATE INDEX IF NOT EXISTS idx_capital_profit_shares_owner ON capital_profit_shares(owner_id, period);

CREATE TABLE IF NOT EXISTS capital_payout_corrections (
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
CREATE INDEX IF NOT EXISTS idx_capital_payout_corrections_original ON capital_payout_corrections(original_transaction_id);
