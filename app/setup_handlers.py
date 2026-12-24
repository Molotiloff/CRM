from __future__ import annotations

from aiogram import Bot, Dispatcher

from app.container import ApplicationContainer
from app.lifecycle import SchedulerLifecycleAdapter
from app.office_cards import OFFICE_CARDS
from app.runtime import BotRuntimeServices
from db_asyncpg.repositories.aml_billing import AMLBillingRepository
from db_asyncpg.repositories.broadcast_audience import BroadcastAudienceRepo
from db_asyncpg.repositories.cash_vault import CashVaultRepo
from db_asyncpg.repositories.client_closure import ClientClosureRepo
from db_asyncpg.repositories.client_invite_links import ClientInviteLinkRepo
from db_asyncpg.repositories.rapira_widgets import RapiraWidgetRepository
from handlers import (
    AcceptShortHandler,
    ActHandler,
    AdminRequestHandler,
    AMLHandler,
    BestChangeHandler,
    BroadcastAllHandler,
    CalcHandler,
    CashRequestsHandler,
    CityAssignHandler,
    ClientsBalancesHandler,
    ClientsHandler,
    ExchangeMonitorHandler,
    ManagersHandler,
    NonZeroHandler,
    OfficeCardsHandler,
    PaymentWatchHandler,
    RateOrderHandler,
    StartHandler,
    UsdtWalletHandler,
    WalletsHandler,
    XEHandler,
    debug_router,
    get_table_delete_router,
    get_table_done_router,
)
from handlers.capital import CapitalHandler
from handlers.cash_vault import CashVaultHandler
from handlers.message_archive import MessageArchiveHandler
from middlewares.message_archive import (
    IncomingMessageArchiveMiddleware,
    OutgoingMessageArchiveMiddleware,
)
from middlewares.silent_accounting_chats import SilentAccountingChatsMiddleware
from middlewares.widget_query import WidgetQueryMiddleware
from services.accounting import MidnightProfitCapitalizationJob, ProfitValuationService
from services.accounting.cash_vault import CASH_VAULT_CITY, CashVaultService
from services.admin_client import (
    ClientBootstrapService,
    ClientDirectoryService,
    ClientGroupService,
    ManagerAdminService,
    NonZeroWalletQueryService,
    UsdtWalletService,
)
from services.admin_client.invite_link_backfill import ClientInviteLinkBackfill
from services.aml import AMLQueueService, AMLService, ThreadedAMLChecker
from services.best_change import (
    BestChangeMonthlyReportPublisher,
    setup_best_change_month_report_scheduler,
)
from services.broadcast import BroadcastService
from services.cash_requests import (
    CMD_MAP,
    FX_CMD_MAP,
    CashRequestService,
    RequestDealCancelService,
    RequestDealDoneService,
    RequestDealReadyService,
    RequestIssueService,
    RequestTimeService,
)
from services.client_balances import (
    ClientBalancesFilterService,
    ClientBalancesQueryService,
    ClientBalancesReportBuilder,
    DailyBalancesReportService,
    ScheduledBalancesReportService,
)
from services.daily_balances_scheduler import setup_daily_balances_scheduler
from services.message_archive import (
    ArchiveRuntimeMetrics,
    LocalMediaStorage,
    MediaDownloadService,
    MessageArchiveLifecycle,
    MessageArchiveMonitor,
    MessageArchiveService,
    MessageExportService,
)
from services.payment_watch import (
    PaymentWatchPoller,
    PaymentWatchService,
    TronscanGateway,
    TronscanSettings,
)
from services.profit_capitalization_scheduler import (
    setup_profit_capitalization_scheduler,
)
from services.rate_order import (
    AbcexWsService,
    OrderbookService,
    RapiraWsService,
    RateOrderService,
)
from services.rate_order.market_quote_provider import RapiraMarketQuoteProvider
from services.rate_order.rapira_widget_service import RapiraWidgetService
from services.request_table.delete_interaction_service import RequestTableDeleteInteractionService
from services.request_table.done_interaction_service import RequestTableDoneInteractionService
from services.request_table.message_builder import RequestTableMessageBuilder
from services.request_table.session_store import RequestTableSessionStore
from services.request_table.table_done_service import RequestTableDoneService
from services.tg_outbox import DealTelegramSyncService, TgOutboxWorker
from services.tg_outbox.routing import InterestCreditTelegramDelivery, TgOutboxDeliveryRouter
from services.wallets import WalletInteractionService, WalletService
from services.xe_api import ConverterAPIService
from telegram_adapters import (
    AiogramBroadcastPresenter,
    AiogramBroadcastSessionStore,
    AiogramExchangeKeyboardPresenter,
    AiogramOrderbookLiveMessageEditor,
    AiogramPaymentWatchNotifier,
    AiogramPaymentWatchPresenter,
    AiogramRequestTableKeyboardPresenter,
    AiogramWalletKeyboardPresenter,
    ChatLockRegistry,
    CityCashMediaStore,
)
from telegram_adapters.client_invite_links import AiogramClientInviteLinkGateway
from telegram_adapters.message_archive import AiogramArchiveMediaSource
from telegram_adapters.widget_api import WidgetApi


def setup_handlers(
    *,
    dp: Dispatcher,
    bot: Bot,
    container: ApplicationContainer,
    ignore_chat_ids: set[int] | None = None,
) -> BotRuntimeServices:
    config = container.config
    repositories = container.operational_repositories
    admin_chat_list = [config.admin_chat_id] if config.admin_chat_id else None
    admin_user_list = config.admin_ids if config.admin_ids else None

    manager_repo = repositories.managers
    settings_repo = repositories.settings
    client_repo = repositories.clients
    wallet_repo = repositories.wallets
    client_wallet_repo = repositories.client_wallets
    client_wallet_tx_repo = repositories.client_wallet_transactions
    live_message_repo = repositories.live_messages
    rate_order_repo = repositories.rate_orders
    exchange_request_repo = repositories.exchange_requests
    payment_watch_repo = repositories.payment_watches
    client_transfer_repo = repositories.client_transfers

    request_chat_id = config.request_chat_id
    city_cash_chats = config.city_cash_chat_map
    silent_accounting_chat_ids = {
        int(chat_id)
        for chat_id in (config.moscow_poets_chat_id, config.moscow_bs_chat_id)
        if chat_id is not None and chat_id != config.capital_chat_id
    }
    capital_chat_ids = {config.capital_chat_id} if config.capital_chat_id is not None else set()
    capital = CapitalHandler(
        container.capital, manager_repo, chat_id=config.capital_chat_id, admin_user_ids=config.admin_ids,
    )
    dp.include_router(capital.router)

    services = BotRuntimeServices()
    services.client_invite_link_backfill = ClientInviteLinkBackfill(
        gateway=AiogramClientInviteLinkGateway(bot),
        repository=ClientInviteLinkRepo(container.pool),
    )
    if config.message_archive_enabled:
        archive_repository = container.crm_repositories.message_archive
        archive_metrics = ArchiveRuntimeMetrics()
        archive_storage = LocalMediaStorage(config.message_archive_media_dir)
        archive_media = MediaDownloadService(
            repo=archive_repository,
            storage=archive_storage,
            telegram_media=AiogramArchiveMediaSource(bot),
            workers=config.message_archive_download_workers,
            queue_size=config.message_archive_download_queue_size,
        )
        archive_service = MessageArchiveService(
            repo=archive_repository,
            attachment_scheduler=archive_media,
            metrics=archive_metrics,
        )
        archive_monitor = MessageArchiveMonitor(
            repo=archive_repository,
            runtime=archive_metrics,
            media_queue=archive_media,
        )
        incoming_archive = IncomingMessageArchiveMiddleware(archive_service, excluded_chat_ids=capital_chat_ids)
        dp.message.outer_middleware(incoming_archive)
        dp.edited_message.outer_middleware(incoming_archive)
        dp.channel_post.outer_middleware(incoming_archive)
        dp.edited_channel_post.outer_middleware(incoming_archive)
        dp.business_message.outer_middleware(incoming_archive)
        dp.edited_business_message.outer_middleware(incoming_archive)
        bot.session.middleware(OutgoingMessageArchiveMiddleware(archive_service, excluded_chat_ids=capital_chat_ids))

        archive_handler = MessageArchiveHandler(
            bot=bot,
            repo=archive_repository,
            client_repo=client_repo,
            manager_repo=manager_repo,
            export_service=MessageExportService(
                repo=archive_repository,
                storage=archive_storage,
                temp_dir=config.message_archive_temp_dir,
                part_size=config.message_archive_export_part_bytes,
            ),
            admin_chat_id=config.admin_chat_id,
            admin_user_ids=set(config.admin_ids),
            export_workers=config.message_archive_export_workers,
        )
        dp.include_router(archive_handler.router)
        services.message_archive = MessageArchiveLifecycle(
            media=archive_media,
            monitor=archive_monitor,
            exports=archive_handler,
        )

    tg_outbox_repository = container.crm_repositories.tg_outbox
    services.tg_outbox_worker = TgOutboxWorker(
        repository=tg_outbox_repository,
        delivery_service=TgOutboxDeliveryRouter(
            deals=DealTelegramSyncService(
                repository=tg_outbox_repository,
                messenger=container.messenger,
                exchange_keyboards=AiogramExchangeKeyboardPresenter(),
            ),
            interest=InterestCreditTelegramDelivery(container.messenger),
        ),
        metrics=container.metrics,
    )
    act_counter_service = container.exchange.act_counter
    payment_watch_service = PaymentWatchService(
        repo=payment_watch_repo,
        settings=settings_repo,
        tronscan_gateway=TronscanGateway(
            settings=TronscanSettings(
                base_url=config.tronscan_api_base_url or "https://apilist.tronscanapi.com",
                api_key=config.tronscan_api_key,
                usdt_contract=config.tronscan_usdt_contract,
            )
        ),
        settlement_service=container.accounting.deal_settlements,
        fulfillment_queue_service=container.accounting.fulfillment_queue,
        timeout_seconds=config.payment_watch_timeout_seconds,
        metrics=container.metrics,
    )
    payment_watch_presenter = AiogramPaymentWatchPresenter()
    services.payment_watch_poller = PaymentWatchPoller(
        notifier=AiogramPaymentWatchNotifier(
            messenger=container.messenger,
            presenter=payment_watch_presenter,
        ),
        service=payment_watch_service,
        interval_seconds=config.payment_watch_poll_interval_seconds,
    )

    managers_handler = ManagersHandler(ManagerAdminService(manager_repo), config.admin_chat_id)
    dp.include_router(managers_handler.router)

    usdt_wallet_handler = UsdtWalletHandler(
        UsdtWalletService(settings_repo),
        admin_chat_ids={config.admin_chat_id} if getattr(config, "admin_chat_id", None) else set(),
    )
    dp.include_router(usdt_wallet_handler.router)

    start_handler = StartHandler(
        ClientBootstrapService(client_wallet_repo),
        silent_chat_ids=silent_accounting_chat_ids,
        on_silent_wallet_ready=container.accounting.cash_chat_registry.sync,
    )
    calc_handler = CalcHandler()
    xe_handler = None
    if config.converter_api_base_url and config.converter_api_token:
        xe_handler = XEHandler(
            repo=manager_repo,
            converter_service=ConverterAPIService(
                base_url=config.converter_api_base_url,
                api_token=config.converter_api_token,
            ),
            admin_chat_ids=admin_chat_list,
            admin_user_ids=admin_user_list,
        )

    office_handler = OfficeCardsHandler(OFFICE_CARDS)
    dp.include_router(office_handler.router)
    dp.include_router(debug_router)

    payment_watch_handler = PaymentWatchHandler(
        repo=manager_repo,
        payment_watch_service=payment_watch_service,
        presenter=payment_watch_presenter,
        admin_chat_ids=admin_chat_list,
        admin_user_ids=admin_user_list,
    )
    dp.include_router(payment_watch_handler.router)

    cash_vault = CashVaultService(
        CashVaultRepo(container.pool), cash_chat_id=city_cash_chats.get(CASH_VAULT_CITY)
    )
    cash_vault_handler = CashVaultHandler(
        manager_repo, cash_vault, admin_user_ids=admin_user_list or (),
    )
    services.market_ws_service = RapiraWsService()
    nonzero_handler = NonZeroHandler(
        NonZeroWalletQueryService(client_wallet_tx_repo, services.market_ws_service.fresh_top_of_book),
        silent_chat_ids=silent_accounting_chat_ids,
        cash_vault=cash_vault,
    )

    services.profit_capitalization_scheduler = SchedulerLifecycleAdapter(
        setup_profit_capitalization_scheduler(
            job=MidnightProfitCapitalizationJob(
                container.exchange.unit_of_work_factory,
                valuation_service=ProfitValuationService(
                    RapiraMarketQuoteProvider(services.market_ws_service)
                ),
                position_service=container.accounting.firm_positions,
            )
        )
    )

    services.orderbook_service = OrderbookService(
        ws_service=services.market_ws_service,
        repo=live_message_repo,
        live_message_editor=AiogramOrderbookLiveMessageEditor(bot=bot),
        exchange_name="Rapira",
        symbol_label="USDT/RUB",
    )

    services.market_ws_service.on_orderbook_update = services.orderbook_service.request_refresh

    services.rapira_widget_service = RapiraWidgetService(repository=RapiraWidgetRepository(container.pool),
        gateway=WidgetApi(bot), orderbook=services.orderbook_service, allow_groups=config.rapira_widget_groups_enabled)
    services.market_ws_service.on_kline = services.rapira_widget_service.on_kline
    dp.update.outer_middleware(WidgetQueryMiddleware(services.rapira_widget_service, manager_repo,
        admin_ids=admin_user_list or [], admin_chat_ids=admin_chat_list or []))

    rapira_monitor_handler = ExchangeMonitorHandler(
        manager_repo,
        orderbook_service=services.orderbook_service,
        command_prefix="рап",
        widget_service=services.rapira_widget_service,
        widget_groups_enabled=config.rapira_widget_groups_enabled,
        admin_chat_ids=admin_chat_list,
        admin_user_ids=admin_user_list,
    )
    dp.include_router(rapira_monitor_handler.router)

    services.abcex_ws_service = AbcexWsService()
    services.abcex_orderbook_service = OrderbookService(
        ws_service=services.abcex_ws_service,
        repo=live_message_repo,
        live_message_editor=AiogramOrderbookLiveMessageEditor(bot=bot),
        exchange_name="ABCEX",
        symbol_label="USDT/RUB",
        live_message_key="orderbook_live_abcex",
    )
    services.abcex_ws_service.on_orderbook_update = (
        services.abcex_orderbook_service.request_refresh
    )
    abcex_monitor_handler = ExchangeMonitorHandler(
        manager_repo,
        orderbook_service=services.abcex_orderbook_service,
        command_prefix="абс",
        admin_chat_ids=admin_chat_list,
        admin_user_ids=admin_user_list,
    )
    dp.include_router(abcex_monitor_handler.router)


    if config.best_change_chat_id and container.accounting.best_change:
        best_change_handler = BestChangeHandler(
            manager_repo,
            service=container.accounting.best_change,
            chat_id=config.best_change_chat_id,
            admin_chat_ids=admin_chat_list,
            admin_user_ids=admin_user_list,
        )
        dp.include_router(best_change_handler.router)
        services.best_change_month_report_scheduler = SchedulerLifecycleAdapter(
            setup_best_change_month_report_scheduler(
                publisher=BestChangeMonthlyReportPublisher(
                    service=container.accounting.best_change,
                    messenger=container.messenger,
                    chat_id=config.best_change_chat_id,
                )
            )
        )

    if config.rate_orders_chat_id:
        rate_order_service = RateOrderService(
            repo=rate_order_repo,
            orders_chat_id=config.rate_orders_chat_id,
            get_current_best_ask=lambda: (
                services.market_ws_service.best_ask if services.market_ws_service else None
            ),
        )
        services.rate_order_service = rate_order_service

        rate_order_handler = RateOrderHandler(
            manager_repo,
            rate_order_service=rate_order_service,
            messenger=container.messenger,
            admin_chat_ids=admin_chat_list,
            admin_user_ids=admin_user_list,
            orders_chat_id=config.rate_orders_chat_id,
        )
        dp.include_router(rate_order_handler.router)

        services.market_ws_service.on_best_ask = (
            lambda ask: rate_order_service.process_best_ask(
                messenger=container.messenger,
                best_ask=ask,
            )
        )

    city_cash_media_store = CityCashMediaStore()
    wallet_interaction_service = WalletInteractionService(
        wallet_service=WalletService(
            repo=client_transfer_repo,
            city_cash_chats=city_cash_chats,
            keyboards=AiogramWalletKeyboardPresenter(),
        )
    )
    wallets_handler = WalletsHandler(
        repositories.managed_client_wallet_transactions,
        interaction_service=wallet_interaction_service,
        city_cash_media_store=city_cash_media_store,
        chat_locks=ChatLockRegistry(),
        admin_chat_ids=admin_chat_list,
        admin_user_ids=admin_user_list,
        ignore_chat_ids=None,
        silent_chat_ids=silent_accounting_chat_ids,
        city_cash_chats=city_cash_chats,
        cash_settlement_service=container.accounting.cash_settlements,
        client_transfer_service=container.crm.client_transfers,
        client_transfer_workflow=container.crm.client_transfer_workflow,
        client_closure_repo=ClientClosureRepo(container.pool),
        default_city=config.default_city,
    )
    accept_short_handler = AcceptShortHandler(
        manager_repo,
        container.exchange.accept_short,
        admin_chat_ids=admin_chat_list,
        admin_user_ids=admin_user_list,
        ignore_chat_ids=None,
        silent_chat_ids=silent_accounting_chat_ids,
    )
    dp.include_router(accept_short_handler.router)

    if silent_accounting_chat_ids:
        silent_accounting_middleware = SilentAccountingChatsMiddleware(
            silent_accounting_chat_ids,
            start_handler=start_handler.on_start,
            wallet_change_handler=wallets_handler.on_currency_change,
            exchange_handler=accept_short_handler.on_silent_exchange,
        )
        dp.message.outer_middleware(silent_accounting_middleware)
        dp.callback_query.outer_middleware(silent_accounting_middleware)

    if request_chat_id:
        act_handler = ActHandler(
            repo=manager_repo,
            act_counter_service=act_counter_service,
            request_chat_ids=[request_chat_id],
            admin_chat_ids=admin_chat_list,
            admin_user_ids=admin_user_list,
        )
        dp.include_router(act_handler.router)

    cash_request_service = CashRequestService(
        repo=repositories.cash_requests,
        router_service=container.cash.router,
        schedule_service=container.cash.schedule,
        cmd_map=CMD_MAP,
        fx_cmd_map=FX_CMD_MAP,
        admin_chat_ids=set(admin_chat_list or []),
        admin_user_ids=set(admin_user_list or []),
        deal_registrar=container.crm.telegram_registrar,
        calculator=container.cash.calculator,
        card_presenter=container.cash.card_presenter,
        card_parser=container.cash.card_parser,
        schedule_coordinator=container.cash.schedule_coordinator,
        metrics=container.metrics,
    )
    cash_requests_handler = CashRequestsHandler(
        repo=manager_repo,
        admin_chat_ids=set(admin_chat_list or []),
        admin_user_ids=set(admin_user_list or []),
        request_service=cash_request_service,
        request_time_service=RequestTimeService(
            repo=manager_repo,
            router_service=container.cash.router,
            schedule_service=container.cash.schedule,
            admin_chat_ids=set(admin_chat_list or []),
            admin_user_ids=set(admin_user_list or []),
            schedule_coordinator=container.cash.schedule_coordinator,
        ),
        request_issue_service=RequestIssueService(
            repo=repositories.client_wallet_transactions,
            admin_chat_ids=set(admin_chat_list or []),
            admin_user_ids=set(admin_user_list or []),
            card_parser=container.cash.card_parser,
        ),
        request_deal_ready_service=RequestDealReadyService(
            repo=manager_repo,
            router_service=container.cash.router,
            schedule_service=container.cash.schedule,
            admin_chat_ids=set(admin_chat_list or []),
            admin_user_ids=set(admin_user_list or []),
            workflow=container.cash.status_workflow,
            card_parser=container.cash.card_parser,
        ),
        request_deal_done_service=RequestDealDoneService(
            repo=manager_repo,
            router_service=container.cash.router,
            schedule_service=container.cash.schedule,
            admin_chat_ids=set(admin_chat_list or []),
            admin_user_ids=set(admin_user_list or []),
            workflow=container.cash.status_workflow,
            card_parser=container.cash.card_parser,
        ),
        request_deal_cancel_service=RequestDealCancelService(
            repo=manager_repo,
            router_service=container.cash.router,
            schedule_service=container.cash.schedule,
            admin_chat_ids=set(admin_chat_list or []),
            admin_user_ids=set(admin_user_list or []),
            workflow=container.cash.status_workflow,
            card_parser=container.cash.card_parser,
        ),
    )
    dp.include_router(cash_requests_handler.router)

    if request_chat_id is not None:
        admin_request_handler = AdminRequestHandler(
            repositories.client_wallets,
            admin_chat_id=config.admin_chat_id,
            request_chat_id=request_chat_id,
            admin_user_ids=config.admin_ids,
        )
        dp.include_router(admin_request_handler.router)

    balances_query_service = ClientBalancesQueryService(wallet_repo)
    balances_filter_service = ClientBalancesFilterService()
    balances_report_builder = ClientBalancesReportBuilder()
    daily_balances_report_service = DailyBalancesReportService(
        query_service=balances_query_service,
        filter_service=balances_filter_service,
        report_builder=balances_report_builder,
    )

    clients_balances_handler = ClientsBalancesHandler(
        report_service=daily_balances_report_service,
        admin_chat_ids=admin_chat_list,
    )
    dp.include_router(clients_balances_handler.router)

    services.daily_balances_scheduler = SchedulerLifecycleAdapter(
        setup_daily_balances_scheduler(
            report_service=ScheduledBalancesReportService(
                report_service=daily_balances_report_service,
                messenger=container.messenger,
                admin_chat_ids=config.schedule_chat_ids,
            ),
            timezone="Asia/Yekaterinburg",
        )
    )

    clients_handler = ClientsHandler(
        ClientDirectoryService(client_repo),
        admin_chat_ids=admin_chat_list,
    )
    dp.include_router(clients_handler.router)

    broadcast_all_handler = BroadcastAllHandler(
        manager_repo,
        broadcast_service=BroadcastService(
            repo=client_repo,
            excluded_chat_ids=silent_accounting_chat_ids | capital_chat_ids,
            inactive_audience=BroadcastAudienceRepo(container.pool) if config.message_archive_enabled else None,
            staff_user_ids=admin_user_list or [],
        ),
        session_store=AiogramBroadcastSessionStore(),
        preview_builder=AiogramBroadcastPresenter(),
        admin_chat_ids=set(admin_chat_list or []),
        admin_user_ids=set(admin_user_list or []),
    )
    dp.include_router(broadcast_all_handler.router)

    city_handler = CityAssignHandler(
        ClientGroupService(client_repo),
        admin_chat_ids=admin_chat_list,
    )
    dp.include_router(city_handler.router)

    if config.getblock:
        aml_service = AMLService(settings=config.getblock)
        services.aml_queue_service = AMLQueueService(
            checker=ThreadedAMLChecker(aml_service),
            tron_balance_provider=payment_watch_service.tronscan_gateway,
            metrics=container.metrics,
        )
        aml_handler = AMLHandler(
            manager_repo,
            aml_queue_service=services.aml_queue_service,
            billing=AMLBillingRepository(container.pool),
            get_available_checks=aml_service.get_available_checks,
            admin_chat_ids=admin_chat_list,
            admin_user_ids=admin_user_list,
        )
        dp.include_router(aml_handler.router)

    dp.include_router(start_handler.router)
    dp.include_router(calc_handler.router)
    if xe_handler:
        dp.include_router(xe_handler.router)
    dp.include_router(nonzero_handler.router)
    dp.include_router(cash_vault_handler.router)
    dp.include_router(wallets_handler.router)

    if request_chat_id:
        sheets_gateway = container.sheets_gateway
        message_builder = RequestTableMessageBuilder()
        request_table_keyboards = AiogramRequestTableKeyboardPresenter()
        dp.include_router(
            get_table_done_router(
                interaction_service=RequestTableDoneInteractionService(
                    repo=exchange_request_repo,
                    request_chat_ids=[request_chat_id],
                    done_service=RequestTableDoneService(sheets_gateway=sheets_gateway),
                    session_store=RequestTableSessionStore(),
                    message_builder=message_builder,
                    sheets_gateway=sheets_gateway,
                    keyboards=request_table_keyboards,
                    deal_service=container.crm.deals,
                )
            )
        )
        dp.include_router(
            get_table_delete_router(
                interaction_service=RequestTableDeleteInteractionService(
                    request_chat_ids=[request_chat_id],
                    session_store=RequestTableSessionStore(),
                    message_builder=message_builder,
                    sheets_gateway=sheets_gateway,
                    keyboards=request_table_keyboards,
                )
            )
        )

    return services
