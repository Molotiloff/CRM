from __future__ import annotations

from datetime import date, datetime
from typing import Protocol
from uuid import UUID

from .direct_models import (
    CapitalDirectFact,
    CapitalFactObservation,
    DirectCapitalOperation,
    RecordedFactRef,
)
from .interest_expense_models import InterestExpenseEntry
from .models import (
    CapitalOwner,
    CapitalOwnerBalances,
    CapitalStatement,
    CapitalTurnover,
    CreateCapitalOwner,
    StatementAccess,
    WalletBinding,
)
from .payout_models import (
    InterestMovement,
    InterestPolicy,
    InterestTerms,
    PayoutPreview,
    ProfitSplitSettings,
    SetInterestTerms,
)
from .payout_posting_models import (
    FixedPayoutPosting,
    OriginalPayoutWallet,
    PayoutCorrectionPreview,
    ProfitDistribution,
    ProfitSharePosting,
)
from .transfer_models import (
    CapitalFunds,
    CapitalTransferCommand,
    CapitalTransferPosting,
    CapitalTransferPreview,
)


class CapitalOwnerRepositoryPort(Protocol):
    async def create_owner(self, command: CreateCapitalOwner) -> CapitalOwner | None: ...

    async def list_owners(self) -> tuple[CapitalOwner, ...]: ...

    async def search_owners(self, name: str) -> tuple[CapitalOwner, ...]: ...

    async def get_owner(self, owner_id: int, *, lock: bool = False) -> CapitalOwner | None: ...

    async def enable_fixed_interest(self, owner_id: int) -> None: ...

    async def change_wallet(
        self, expected: WalletBinding, *, client_id: int, actor_id: int,
    ) -> WalletBinding: ...

    async def get_statement_access(self, owner_id: int) -> StatementAccess: ...

    async def change_statement_access(
        self, current: StatementAccess, *, telegram_user_id: int | None, actor_id: int,
    ) -> StatementAccess: ...


class CapitalStatementRepositoryPort(Protocol):
    async def get_owner_balances(self) -> tuple[CapitalOwnerBalances, ...]: ...

    async def get_turnover(self, *, recent_limit: int) -> CapitalTurnover: ...

    async def get_work_statement(self, owner_id: int) -> CapitalStatement | None: ...

    async def get_personal_statement(
        self, telegram_user_id: int, *, owner_id: int | None,
    ) -> CapitalStatement | None: ...


class InterestExpenseRepositoryPort(Protocol):
    async def get_entries(self, *, since: datetime, before: datetime) -> tuple[InterestExpenseEntry, ...]: ...


class CapitalTransferRepositoryPort(Protocol):
    async def get_funds(self, owner_id: int, currency_code: str) -> CapitalFunds: ...

    async def is_cash_account(self, client_id: int, currency_code: str) -> bool: ...

    async def save_preview(self, preview: CapitalTransferPreview) -> None: ...

    async def lock_preview(
        self, preview_id: UUID,
    ) -> tuple[CapitalTransferPreview, CapitalTransferPosting | None] | None: ...

    async def complete(
        self, preview: CapitalTransferPreview, *, wallet_transaction_id: int, idempotency_key: str,
    ) -> CapitalTransferPosting: ...

    async def append_movement(
        self, command: CapitalTransferCommand, *, source_ref: str, idempotency_key: str,
        actor_id: int, wallet_transaction_id: int | None = None,
    ) -> int: ...


class CapitalDirectFactRepositoryPort(Protocol):
    async def read_recorded(self, reference: RecordedFactRef) -> CapitalFactObservation: ...

    async def find_recorded_fact(self, source_ref: str) -> RecordedFactRef | None: ...

    async def save(self, observation: CapitalFactObservation, *, actor_id: int) -> CapitalDirectFact: ...

    async def lock_fact(self, source_ref: str) -> CapitalDirectFact | None: ...

    async def mark_review(self, fact: CapitalDirectFact, *, actor_id: int, reason: str) -> CapitalDirectFact: ...

    async def claim(self, source_ref: str, operation_id: UUID) -> bool: ...


class CapitalDirectOperationRepositoryPort(Protocol):
    async def save_preview(self, operation: DirectCapitalOperation) -> None: ...

    async def lock_operation(self, operation_id: UUID) -> DirectCapitalOperation | None: ...

    async def record_transition(self, operation: DirectCapitalOperation, *, actor_id: int) -> None: ...


class CapitalPayoutPreviewRepositoryPort(Protocol):
    async def get_interest_policy(self) -> InterestPolicy | None: ...

    async def get_interest_terms(
        self, owner_id: int, currency_code: str, *, before: date | None = None,
    ) -> tuple[InterestTerms, ...]: ...

    async def add_interest_terms(self, command: SetInterestTerms, *, actor_id: int) -> InterestTerms: ...

    async def get_interest_movements(
        self, owner_id: int, currency_code: str, *, before: date,
    ) -> tuple[InterestMovement, ...]: ...

    async def get_split_settings(self) -> ProfitSplitSettings | None: ...

    async def lock_split_period(self, period: date) -> None: ...

    async def replace_preview(self, preview: PayoutPreview) -> None: ...

    async def get_preview(self, preview_id: UUID, *, lock: bool = False) -> PayoutPreview | None: ...

    async def approve(self, preview_id: UUID, *, at: datetime) -> datetime: ...


class CapitalPayoutPostingRepositoryPort(Protocol):
    async def get_fixed(self, owner_id: int, period: date, currency: str) -> FixedPayoutPosting | None: ...

    async def record_fixed(
        self, preview: PayoutPreview, *, actor_id: int, transaction_id: int | None,
    ) -> FixedPayoutPosting: ...

    async def get_distribution(self, period: date) -> ProfitDistribution | None: ...

    async def create_distribution(self, distribution: ProfitDistribution, *, preview_id: UUID) -> None: ...

    async def record_share(
        self, period: date, share: ProfitSharePosting, *, actor_id: int, transaction_id: int | None,
    ) -> ProfitSharePosting: ...


class CapitalPayoutCorrectionRepositoryPort(Protocol):
    async def get_original_wallet(self, transaction_id: int) -> OriginalPayoutWallet | None: ...

    async def save_preview(self, preview: PayoutCorrectionPreview) -> None: ...

    async def lock_preview(self, preview_id: UUID) -> PayoutCorrectionPreview | None: ...

    async def record(self, preview_id: UUID, *, transaction_id: int) -> datetime: ...
