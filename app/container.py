from __future__ import annotations

from dataclasses import dataclass

import asyncpg

from api.queries import BalanceQueryService, ClientQueryService, DashboardQueryService
from api.rate_providers import GutilsFirmRateProvider
from api.read_repositories import (
    BalanceReadRepository,
    ClientReadRepository,
    DashboardReadRepository,
)
from api.repositories import UserRepository
from config import Config
from db_asyncpg.adapters import (
    ActCounterLedgerRepositoryAdapter,
    ClientWalletScheduleContextAdapter,
    ClientWalletTransactionRepositoryAdapter,
    DealSourceRecordReaderAdapter,
    DealSourceRepositoryAdapter,
    ManagedClientWalletTransactionRepositoryAdapter,
)
from db_asyncpg.ports.administration import ManagerRepositoryPort, SettingsRepositoryPort
from db_asyncpg.ports.clients import ClientRepositoryPort, WalletRepositoryPort
from db_asyncpg.ports.exchange import ExchangeRequestRepositoryPort
from db_asyncpg.ports.market import LiveMessageRepositoryPort, RateOrderRepositoryPort
from db_asyncpg.ports.payment_watch import PaymentWatchRepositoryPort
from db_asyncpg.ports.workflows import (
    ActCounterLedgerRepositoryPort,
    CashRequestContextRepositoryPort,
    ClientTransferRepositoryPort,
    ClientWalletRepositoryPort,
    ClientWalletTransactionRepositoryPort,
    ExchangeCommandRepositoryPort,
    ManagedClientWalletTransactionRepositoryPort,
)
from db_asyncpg.repositories import (
    ActCounterRepo,
    ClientsRepo,
    ExchangeRequestsRepo,
    LiveMessagesRepo,
    ManagersRepo,
    PaymentWatchRepo,
    RateOrdersRepo,
    RequestScheduleRepo,
    SettingsRepo,
    TransactionsRepo,
)
from db_asyncpg.repositories.capital import CapitalStatementsRepo
from db_asyncpg.repositories.capital_interest_expenses import CapitalInterestExpensesRepo
from db_asyncpg.repositories.cash_chat_registry import CashChatRegistryRepo
from db_asyncpg.repositories.client_transfers import ClientTransferRepository
from db_asyncpg.repositories.deal_workflow import DealWorkflowRepository
from db_asyncpg.repositories.deals import DealRepository
from db_asyncpg.repositories.deliveries import DeliveryRepository
from db_asyncpg.repositories.invoices import InvoiceRepository
from db_asyncpg.repositories.message_archive import MessageArchiveRepo
from db_asyncpg.repositories.shadow_comparisons import ShadowComparisonsRepo
from db_asyncpg.repositories.tg_outbox import TgOutboxRepository
from db_asyncpg.uow import AsyncpgUnitOfWork
from gutils.requests_sheet_gateway import (
    GutilsSheetsTradeGateway,
    ThreadedSheetsTradeGateway,
)
from observability import InMemoryMetrics, MetricsPort
from services.accounting import (
    CashChatRegistrySyncService,
    DashboardComparisonService,
    FirmPositionAccountingService,
    ManualCashService,
    PartnerPurchaseAllocationService,
    ProfitAccrualService,
    WalletFactService,
)
from services.accounting.cash_settlement_service import CashSettlementService
from services.accounting.cash_vault import CASH_VAULT_CITY
from services.accounting.fulfillment_service import FulfillmentQueueService
from services.act_counter import ActCounterService
from services.best_change import BestChangeService
from services.capital.bindings import CapitalStatementBindings, CapitalWalletBindings
from services.capital.direct_facts import CapitalDirectFacts
from services.capital.direct_transfers import CapitalDirectTransfers
from services.capital.fixed_interest import CapitalFixedInterest
from services.capital.interest_expenses import InterestExpenses
from services.capital.interest_settings import CapitalInterestSettings
from services.capital.owners import CapitalOwners
from services.capital.payout_corrections import CapitalPayoutCorrections
from services.capital.payout_posting import CapitalPayoutPosting
from services.capital.profit_split import CapitalProfitSplit
from services.capital.statements import CapitalStatements
from services.capital.transfers import CapitalWalletTransfers
from services.cash_requests.calculator import CashRequestCalculator
from services.cash_requests.card_parser import CashCardParser
from services.cash_requests.card_presenter import CashCardPresenter
from services.cash_requests.deal_status_workflow import CashDealStatusWorkflow
from services.cash_requests.edit_cash_request import EditCashRequest
from services.cash_requests.request_router_service import RequestRouterService
from services.cash_requests.request_schedule_service import RequestScheduleService
from services.cash_requests.schedule_coordinator import CashScheduleCoordinator
from services.crm.cash_deal_source_adapter import CashDealSourceAdapter
from services.crm.client_transfer_service import ClientTransferService
from services.crm.client_transfer_workflow import ClientTransferWorkflow
from services.crm.deal_events import DealEventBus
from services.crm.deal_service import DealService
from services.crm.deal_source_adapter import DealSourceAdapterRegistry
from services.crm.deal_source_mutation import DealSourceMutationService
from services.crm.deal_status_policy import DealStatusPolicy
from services.crm.delivery_service import DeliveryService
from services.crm.exchange_deal_source_adapter import ExchangeDealSourceAdapter
from services.crm.fulfillment_deal_source_adapter import FulfillmentDealSourceAdapter
from services.crm.invoice_service import InvoiceService
from services.crm.telegram_deal_registrar import TelegramDealRegistrar
from services.exchange.accept_short_service import AcceptShortService
from services.exchange.balance_service import ExchangeBalanceService
from services.exchange.calculator import ExchangeCalculator
from services.exchange.notification_builder import ExchangeNotificationBuilder
from services.exchange.source_link_service import ExchangeSourceLinkService
from services.exchange.text_builder import ExchangeTextBuilder
from services.exchange.transaction_service import ExchangeTransactionService
from services.exchange.wallet_presenter import ExchangeWalletPresenter
from services.message_archive.ports import MessageArchiveRepositoryPort
from services.messaging import DeferredMessenger, MessengerPort
from services.payment_watch.settlement_service import DealSettlementService
from services.request_table import AsyncSheetsTradeGateway
from services.unit_of_work import UnitOfWorkFactory, UnitOfWorkPort
from telegram_adapters import AiogramCashKeyboardPresenter, AiogramExchangeKeyboardPresenter


@dataclass(frozen=True, slots=True)
class OperationalRepositories:
    """Narrow repository views used by application and Telegram services."""

    managers: ManagerRepositoryPort
    settings: SettingsRepositoryPort
    clients: ClientRepositoryPort
    wallets: WalletRepositoryPort
    client_wallets: ClientWalletRepositoryPort
    cash_requests: CashRequestContextRepositoryPort
    client_wallet_transactions: ClientWalletTransactionRepositoryPort
    managed_client_wallet_transactions: ManagedClientWalletTransactionRepositoryPort
    client_transfers: ClientTransferRepositoryPort
    exchange_requests: ExchangeRequestRepositoryPort
    exchange_commands: ExchangeCommandRepositoryPort
    live_messages: LiveMessageRepositoryPort
    rate_orders: RateOrderRepositoryPort
    act_counter_ledger: ActCounterLedgerRepositoryPort
    payment_watches: PaymentWatchRepositoryPort

    @classmethod
    def build(cls, pool: asyncpg.Pool) -> OperationalRepositories:
        clients = ClientsRepo(pool)
        transactions = TransactionsRepo(pool)
        managers = ManagersRepo(pool)
        schedule = RequestScheduleRepo(pool)
        client_transactions = ClientWalletTransactionRepositoryAdapter(clients, transactions)
        return cls(
            managers=managers,
            settings=SettingsRepo(pool),
            clients=clients,
            wallets=clients,
            client_wallets=clients,
            cash_requests=ClientWalletScheduleContextAdapter(clients, schedule),
            client_wallet_transactions=client_transactions,
            managed_client_wallet_transactions=(
                ManagedClientWalletTransactionRepositoryAdapter(clients, transactions, managers)
            ),
            client_transfers=client_transactions,
            exchange_requests=ExchangeRequestsRepo(pool),
            exchange_commands=ClientWalletScheduleContextAdapter(clients, schedule),
            live_messages=LiveMessagesRepo(pool),
            rate_orders=RateOrdersRepo(pool),
            act_counter_ledger=ActCounterLedgerRepositoryAdapter(
                clients, transactions, ActCounterRepo(pool)
            ),
            payment_watches=PaymentWatchRepo(pool),
        )


@dataclass(frozen=True, slots=True)
class CrmRepositories:
    users: UserRepository
    client_reads: ClientReadRepository
    balance_reads: BalanceReadRepository
    dashboard_reads: DashboardReadRepository
    deals: DealRepository
    deal_workflow: DealWorkflowRepository
    tg_outbox: TgOutboxRepository
    deal_sources: DealSourceRepositoryAdapter
    message_archive: MessageArchiveRepositoryPort


@dataclass(frozen=True, slots=True)
class CrmServices:
    deliveries: DeliveryService
    invoices: InvoiceService
    event_bus: DealEventBus
    deals: DealService
    telegram_registrar: TelegramDealRegistrar
    source_mutation: DealSourceMutationService
    client_transfers: ClientTransferService
    client_transfer_workflow: ClientTransferWorkflow


@dataclass(frozen=True, slots=True)
class ApiQueryServices:
    clients: ClientQueryService
    balances: BalanceQueryService
    dashboard: DashboardQueryService


@dataclass(frozen=True, slots=True)
class CashServices:
    router: RequestRouterService
    schedule: RequestScheduleService
    schedule_coordinator: CashScheduleCoordinator
    calculator: CashRequestCalculator
    card_parser: CashCardParser
    card_presenter: CashCardPresenter
    status_workflow: CashDealStatusWorkflow


@dataclass(frozen=True, slots=True)
class ExchangeServices:
    accept_short: AcceptShortService
    unit_of_work_factory: UnitOfWorkFactory
    balance: ExchangeBalanceService
    calculator: ExchangeCalculator
    text_builder: ExchangeTextBuilder
    transaction: ExchangeTransactionService
    source_links: ExchangeSourceLinkService
    notifications: ExchangeNotificationBuilder
    wallet_presenter: ExchangeWalletPresenter
    act_counter: ActCounterService


@dataclass(frozen=True, slots=True)
class AccountingServices:
    firm_positions: FirmPositionAccountingService
    cash_chat_registry: CashChatRegistrySyncService
    wallet_facts: WalletFactService
    deal_settlements: DealSettlementService
    fulfillment_queue: FulfillmentQueueService
    cash_settlements: CashSettlementService
    partner_allocations: PartnerPurchaseAllocationService
    profit_accruals: ProfitAccrualService
    best_change: BestChangeService | None
    manual_cash: ManualCashService


@dataclass(frozen=True, slots=True)
class CapitalServices:
    owners: CapitalOwners
    wallets: CapitalWalletBindings
    statement_access: CapitalStatementBindings
    statements: CapitalStatements
    interest_expenses: InterestExpenses
    interest_settings: CapitalInterestSettings
    transfers: CapitalWalletTransfers
    direct_facts: CapitalDirectFacts
    direct_transfers: CapitalDirectTransfers
    fixed_interest: CapitalFixedInterest
    profit_split: CapitalProfitSplit
    payout_posting: CapitalPayoutPosting
    payout_corrections: CapitalPayoutCorrections


@dataclass(frozen=True, slots=True)
class ApplicationContainer:
    config: Config
    pool: asyncpg.Pool
    operational_repositories: OperationalRepositories
    crm_repositories: CrmRepositories
    crm: CrmServices
    api_queries: ApiQueryServices
    cash: CashServices
    exchange: ExchangeServices
    accounting: AccountingServices
    capital: CapitalServices
    sheets_gateway: AsyncSheetsTradeGateway
    rate_provider: GutilsFirmRateProvider
    messenger: MessengerPort
    metrics: MetricsPort

    @classmethod
    def build(
        cls,
        config: Config,
        pool: asyncpg.Pool,
        *,
        messenger: MessengerPort | None = None,
    ) -> ApplicationContainer:
        transport_messenger = messenger or DeferredMessenger()
        metrics = InMemoryMetrics()
        operational = OperationalRepositories.build(pool)
        source_reader = DealSourceRecordReaderAdapter(
            operational.exchange_requests,
            RequestScheduleRepo(pool),
        )
        crm_repositories = CrmRepositories(
            users=UserRepository(pool),
            client_reads=ClientReadRepository(pool),
            balance_reads=BalanceReadRepository(pool),
            dashboard_reads=DashboardReadRepository(pool),
            deals=DealRepository(pool),
            deal_workflow=DealWorkflowRepository(pool),
            tg_outbox=TgOutboxRepository(pool),
            deal_sources=DealSourceRepositoryAdapter(source_reader),
            message_archive=MessageArchiveRepo(pool),
        )
        event_bus = DealEventBus(max_subscribers=config.api_ws_max_connections)
        deal_service = DealService(
            crm_repositories.deals,
            event_bus,
            DealStatusPolicy(crm_repositories.deal_workflow),
            metrics=metrics,
        )
        telegram_registrar = TelegramDealRegistrar(
            deal_service,
            default_city=config.default_city,
        )
        request_router = RequestRouterService(
            request_chat_id=config.request_chat_id,
            city_cash_chats=config.cash_chat_map,
            city_schedule_chats=config.city_schedule_chats,
            default_city=config.default_city,
        )
        request_schedule = RequestScheduleService(
            repo=RequestScheduleRepo(pool),
            router_service=request_router,
        )
        cash_schedule_coordinator = CashScheduleCoordinator(
            router_service=request_router,
            schedule_service=request_schedule,
        )
        cash_calculator = CashRequestCalculator()
        cash_card_parser = CashCardParser()
        cash_keyboards = AiogramCashKeyboardPresenter()
        cash_card_presenter = CashCardPresenter(cash_keyboards)

        def build_unit_of_work() -> UnitOfWorkPort:
            return AsyncpgUnitOfWork(pool)

        unit_of_work_factory: UnitOfWorkFactory = build_unit_of_work
        exchange_balance = ExchangeBalanceService(unit_of_work_factory)
        request_chat_ids = set(config.cash_chat_map.values())
        if config.request_chat_id is not None:
            request_chat_ids.add(config.request_chat_id)
        firm_positions = FirmPositionAccountingService(unit_of_work_factory)
        cash_settlements = CashSettlementService(
            unit_of_work_factory,
            vault_chat_id=config.city_cash_chat_map.get(CASH_VAULT_CITY),
        )
        cash_status_workflow = CashDealStatusWorkflow(
            router_service=request_router,
            schedule_coordinator=cash_schedule_coordinator,
            keyboards=cash_keyboards,
            settlement_service=cash_settlements,
        )
        fulfillment_queue = FulfillmentQueueService(
            unit_of_work_factory,
            default_city=config.default_city,
        )
        accounting = AccountingServices(
            firm_positions=firm_positions,
            manual_cash=ManualCashService(unit_of_work_factory),
            wallet_facts=WalletFactService(unit_of_work_factory),
            deal_settlements=DealSettlementService(
                unit_of_work_factory,
                fulfillment_queue_service=fulfillment_queue,
            ),
            fulfillment_queue=fulfillment_queue,
            cash_settlements=cash_settlements,
            partner_allocations=PartnerPurchaseAllocationService(
                unit_of_work_factory,
                position_service=firm_positions,
            ),
            profit_accruals=ProfitAccrualService(unit_of_work_factory),
            best_change=(
                BestChangeService(
                    unit_of_work_factory,
                    chat_id=config.best_change_chat_id,
                )
                if config.best_change_chat_id is not None
                else None
            ),
            cash_chat_registry=CashChatRegistrySyncService(
                CashChatRegistryRepo(pool),
                city_cash_chats=config.city_cash_chat_map,
                moscow_rub_cash_chats={
                    name: chat_id
                    for name, chat_id in (
                        ("Поэты", config.moscow_poets_chat_id),
                        ("BS", config.moscow_bs_chat_id),
                    )
                    if chat_id is not None
                },
                request_chat_ids=frozenset(request_chat_ids),
            ),
        )
        exchange_calculator = ExchangeCalculator()
        exchange_text_builder = ExchangeTextBuilder()
        exchange_transaction = ExchangeTransactionService(
            unit_of_work_factory=unit_of_work_factory,
            balance_service=exchange_balance,
            deal_service=deal_service,
        )
        exchange_source_links = ExchangeSourceLinkService(operational.exchange_requests)
        exchange_notifications = ExchangeNotificationBuilder()
        exchange_wallet_presenter = ExchangeWalletPresenter()
        exchange_act_counter = ActCounterService(operational.act_counter_ledger)
        accept_short = AcceptShortService(
            operational.exchange_commands,
            request_chat_id=config.request_chat_id,
            act_counter_service=exchange_act_counter,
            deal_registrar=telegram_registrar,
            unit_of_work_factory=unit_of_work_factory,
            balance_service=exchange_balance,
            calculator=exchange_calculator,
            text_builder=exchange_text_builder,
            transaction_service=exchange_transaction,
            source_links=exchange_source_links,
            notification_builder=exchange_notifications,
            wallet_presenter=exchange_wallet_presenter,
            keyboards=AiogramExchangeKeyboardPresenter(),
            metrics=metrics,
        )
        exchange = ExchangeServices(
            accept_short=accept_short,
            unit_of_work_factory=unit_of_work_factory,
            balance=exchange_balance,
            calculator=exchange_calculator,
            text_builder=exchange_text_builder,
            transaction=exchange_transaction,
            source_links=exchange_source_links,
            notifications=exchange_notifications,
            wallet_presenter=exchange_wallet_presenter,
            act_counter=exchange_act_counter,
        )
        cash_source_edit = EditCashRequest(
            repo=operational.cash_requests,
            router_service=request_router,
            schedule_service=request_schedule,
            calculator=cash_calculator,
            card_presenter=cash_card_presenter,
            card_parser=cash_card_parser,
            schedule_coordinator=cash_schedule_coordinator,
            metrics=metrics,
        )
        source_mutation = DealSourceMutationService(
            deal_service=deal_service,
            unit_of_work_factory=unit_of_work_factory,
            adapters=DealSourceAdapterRegistry(
                (
                    ExchangeDealSourceAdapter(
                        repository=crm_repositories.deal_sources,
                        balance_service=exchange.balance,
                        request_chat_id=config.request_chat_id,
                    ),
                    CashDealSourceAdapter(
                        repository=crm_repositories.deal_sources,
                        cash_edit=cash_source_edit,
                    ),
                    FulfillmentDealSourceAdapter(),
                )
            ),
        )
        sheets_gateway = ThreadedSheetsTradeGateway(GutilsSheetsTradeGateway())
        dashboard_provider = GutilsFirmRateProvider(sheets_gateway)
        api_queries = ApiQueryServices(
            clients=ClientQueryService(crm_repositories.client_reads),
            balances=BalanceQueryService(crm_repositories.balance_reads),
            dashboard=DashboardQueryService(
                dashboard_repository=crm_repositories.dashboard_reads,
                rate_provider=dashboard_provider,
                sheet_provider=dashboard_provider,
                source_mode=config.main_dashboard_source_mode,
                comparison_service=DashboardComparisonService(
                    absolute_tolerance=config.dashboard_shadow_absolute_tolerance,
                    relative_tolerance=config.dashboard_shadow_relative_tolerance,
                ),
                comparison_repository=ShadowComparisonsRepo(pool),
            ),
        )
        client_transfers = ClientTransferService(ClientTransferRepository(pool), event_bus)
        fixed_interest = CapitalFixedInterest(unit_of_work_factory)
        return cls(
            config=config,
            pool=pool,
            operational_repositories=operational,
            crm_repositories=crm_repositories,
            crm=CrmServices(
                deliveries=DeliveryService(DeliveryRepository(pool), event_bus),
                invoices=InvoiceService(InvoiceRepository(pool, request_chat_id=config.request_chat_id), event_bus),
                event_bus=event_bus,
                deals=deal_service,
                telegram_registrar=telegram_registrar,
                source_mutation=source_mutation,
                client_transfers=client_transfers,
                client_transfer_workflow=ClientTransferWorkflow(
                    client_transfers, transport_messenger
                ),
            ),
            api_queries=api_queries,
            cash=CashServices(
                router=request_router,
                schedule=request_schedule,
                schedule_coordinator=cash_schedule_coordinator,
                calculator=cash_calculator,
                card_parser=cash_card_parser,
                card_presenter=cash_card_presenter,
                status_workflow=cash_status_workflow,
            ),
            exchange=exchange,
            accounting=accounting,
            capital=CapitalServices(
                owners=CapitalOwners(unit_of_work_factory),
                wallets=CapitalWalletBindings(unit_of_work_factory),
                statement_access=CapitalStatementBindings(unit_of_work_factory),
                statements=CapitalStatements(CapitalStatementsRepo(pool)),
                interest_expenses=InterestExpenses(CapitalInterestExpensesRepo(pool)),
                interest_settings=CapitalInterestSettings(unit_of_work_factory),
                transfers=CapitalWalletTransfers(unit_of_work_factory),
                direct_facts=CapitalDirectFacts(unit_of_work_factory),
                direct_transfers=CapitalDirectTransfers(unit_of_work_factory),
                fixed_interest=fixed_interest,
                profit_split=CapitalProfitSplit(unit_of_work_factory),
                payout_posting=CapitalPayoutPosting(unit_of_work_factory, fixed_interest),
                payout_corrections=CapitalPayoutCorrections(unit_of_work_factory),
            ),
            sheets_gateway=sheets_gateway,
            rate_provider=dashboard_provider,
            messenger=transport_messenger,
            metrics=metrics,
        )
