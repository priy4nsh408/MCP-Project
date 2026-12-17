from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar

from sqlalchemy.orm import Session, sessionmaker

from audit.audit_logger import record_audit
from database.models import Account, Transaction
from security.authentication import Principal
from security.authorization import require_confirmation, require_write_permission

from .errors import (
    AccountNotFoundError,
    BankingError,
    DatabaseError,
    InsufficientFundsError,
    TransactionNotFoundError,
    ValidationError,
)


TRANSACTION_TYPES = ("Debit", "Credit")
# Numeric(15, 2) holds at most 13 integer digits.
MAX_AMOUNT = Decimal("9999999999999.99")
MAX_TEXT_LENGTH = 100

Result = TypeVar("Result")


class WriteService:
    """Transactional mutations on transactions, kept consistent with balances.

    Every successful write changes the transaction row, the owning account's
    balance and one SUCCESS audit record in a single database transaction, so
    either all three are committed or none is. Any failure after the caller
    has been authenticated is rolled back and recorded as a FAILED audit row.
    """

    def __init__(self, session_factory: sessionmaker) -> None:
        self.session_factory = session_factory

    # ------------------------------------------------------------------ create
    def create_transaction(
        self,
        principal: Principal,
        *,
        account_id: int,
        transaction_date: date,
        spending_category: str,
        payment_channel: str,
        transaction_type: str,
        transaction_amount: Decimal,
    ) -> dict[str, Any]:
        def mutate(session: Session) -> dict[str, Any]:
            category = self._clean_text(spending_category, "spending_category")
            channel = self._clean_text(payment_channel, "payment_channel")
            kind = self._clean_type(transaction_type)
            amount = self._clean_amount(transaction_amount)

            account = self._locked_account(session, account_id)
            self._apply_balance(account, self._effect(kind, amount))
            transaction = Transaction(
                account_id=account_id,
                transaction_date=transaction_date,
                spending_category=category,
                payment_channel=channel,
                transaction_type=kind,
                transaction_amount=amount,
            )
            session.add(transaction)
            session.flush()
            result = self._transaction_dict(transaction, account)
            self._audit_success(
                session, principal, "create_transaction",
                transaction.transaction_id, None, result,
            )
            return result

        return self._run(
            principal, "create_transaction", "account", account_id, mutate
        )

    # ------------------------------------------------------------------ update
    def update_transaction(
        self,
        principal: Principal,
        *,
        transaction_id: int,
        transaction_date: date | None = None,
        spending_category: str | None = None,
        payment_channel: str | None = None,
        transaction_type: str | None = None,
        transaction_amount: Decimal | None = None,
    ) -> dict[str, Any]:
        def mutate(session: Session) -> dict[str, Any]:
            if all(
                value is None
                for value in (
                    transaction_date,
                    spending_category,
                    payment_channel,
                    transaction_type,
                    transaction_amount,
                )
            ):
                raise ValidationError("at least one transaction field must be supplied")
            category = (
                self._clean_text(spending_category, "spending_category")
                if spending_category is not None else None
            )
            channel = (
                self._clean_text(payment_channel, "payment_channel")
                if payment_channel is not None else None
            )
            kind = self._clean_type(transaction_type) if transaction_type is not None else None
            amount = (
                self._clean_amount(transaction_amount)
                if transaction_amount is not None else None
            )

            transaction = self._locked_transaction(session, transaction_id)
            account = self._locked_account(session, transaction.account_id)
            old_value = self._transaction_dict(transaction, account)
            old_effect = self._effect(
                transaction.transaction_type, transaction.transaction_amount
            )

            if transaction_date is not None:
                transaction.transaction_date = transaction_date
            if category is not None:
                transaction.spending_category = category
            if channel is not None:
                transaction.payment_channel = channel
            if kind is not None:
                transaction.transaction_type = kind
            if amount is not None:
                transaction.transaction_amount = amount

            new_effect = self._effect(
                transaction.transaction_type, transaction.transaction_amount
            )
            self._apply_balance(account, new_effect - old_effect)
            session.flush()
            result = self._transaction_dict(transaction, account)
            self._audit_success(
                session, principal, "update_transaction",
                transaction_id, old_value, result,
            )
            return result

        return self._run(
            principal, "update_transaction", "transaction", transaction_id, mutate
        )

    # ------------------------------------------------------------------ delete
    def delete_transaction(
        self, principal: Principal, *, transaction_id: int, confirmation: str | None
    ) -> dict[str, Any]:
        def mutate(session: Session) -> dict[str, Any]:
            require_confirmation(confirmation)
            transaction = self._locked_transaction(session, transaction_id)
            account = self._locked_account(session, transaction.account_id)
            old_value = self._transaction_dict(transaction, account)
            self._apply_balance(
                account,
                -self._effect(
                    transaction.transaction_type, transaction.transaction_amount
                ),
            )
            session.delete(transaction)
            session.flush()
            self._audit_success(
                session, principal, "delete_transaction",
                transaction_id, old_value, None,
            )
            return {
                "transaction_id": transaction_id,
                "deleted": True,
                "account_id": account.account_id,
                "account_balance": format(account.account_balance, "f"),
            }

        return self._run(
            principal, "delete_transaction", "transaction", transaction_id, mutate
        )

    # ---------------------------------------------------------------- plumbing
    def _run(
        self,
        principal: Principal,
        operation: str,
        entity_type: str,
        entity_id: int,
        mutate: Callable[[Session], Result],
    ) -> Result:
        try:
            require_write_permission(principal, operation)
            with self.session_factory.begin() as session:
                return mutate(session)
        except BankingError as error:
            self._record_failure(principal, operation, entity_type, entity_id, error)
            raise
        except Exception as error:
            database_error = DatabaseError(f"{operation} failed")
            self._record_failure(
                principal, operation, entity_type, entity_id, database_error
            )
            raise database_error from error

    @staticmethod
    def _audit_success(
        session: Session,
        principal: Principal,
        operation: str,
        entity_id: int,
        old_value: Any,
        new_value: Any,
    ) -> None:
        record_audit(
            session,
            actor_id=principal.actor_id,
            operation=operation,
            entity_type="transaction",
            entity_id=entity_id,
            old_value=old_value,
            new_value=new_value,
            status="SUCCESS",
        )

    def _record_failure(
        self,
        principal: Principal,
        operation: str,
        entity_type: str,
        entity_id: int,
        error: BankingError,
    ) -> None:
        # Written in its own transaction because the mutation's transaction
        # has already been rolled back. Auditing must never mask the original
        # error, so a failure here is ignored.
        try:
            with self.session_factory.begin() as session:
                record_audit(
                    session,
                    actor_id=principal.actor_id,
                    operation=operation,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    old_value=None,
                    new_value={"error_code": error.code, "message": str(error)},
                    status="FAILED",
                )
        except Exception:
            pass

    @staticmethod
    def _locked_account(session: Session, account_id: int) -> Account:
        # SELECT ... FOR UPDATE on PostgreSQL serializes concurrent writers on
        # the same account so balance arithmetic cannot interleave.
        account = session.get(Account, account_id, with_for_update=True)
        if account is None:
            raise AccountNotFoundError(f"Account {account_id} was not found")
        return account

    @staticmethod
    def _locked_transaction(session: Session, transaction_id: int) -> Transaction:
        transaction = session.get(Transaction, transaction_id, with_for_update=True)
        if transaction is None:
            raise TransactionNotFoundError(
                f"Transaction {transaction_id} was not found"
            )
        return transaction

    @staticmethod
    def _effect(transaction_type: str, amount: Decimal) -> Decimal:
        """Signed change a transaction makes to its account balance."""
        return amount if transaction_type == "Credit" else -amount

    @staticmethod
    def _apply_balance(account: Account, delta: Decimal) -> None:
        new_balance = account.account_balance + delta
        if new_balance < 0:
            raise InsufficientFundsError(
                f"Account {account.account_id} balance "
                f"{format(account.account_balance, 'f')} cannot cover this change "
                f"of {format(delta, 'f')}"
            )
        account.account_balance = new_balance

    @staticmethod
    def _clean_text(value: str, field_name: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValidationError(f"{field_name} must not be blank")
        cleaned = value.strip()
        if len(cleaned) > MAX_TEXT_LENGTH:
            raise ValidationError(
                f"{field_name} must be at most {MAX_TEXT_LENGTH} characters"
            )
        return cleaned

    @staticmethod
    def _clean_type(value: str) -> str:
        cleaned = value.strip().capitalize() if isinstance(value, str) else value
        if cleaned not in TRANSACTION_TYPES:
            raise ValidationError("transaction_type must be Debit or Credit")
        return cleaned

    @staticmethod
    def _clean_amount(amount: Decimal) -> Decimal:
        try:
            if not isinstance(amount, Decimal) or not amount.is_finite():
                raise ValidationError("transaction amount must be numeric")
            if amount <= 0:
                raise ValidationError("transaction amount must be positive")
            if amount > MAX_AMOUNT:
                raise ValidationError("transaction amount is too large")
            if amount != amount.quantize(Decimal("0.01")):
                raise ValidationError(
                    "transaction amount must have at most two decimal places"
                )
            return amount.quantize(Decimal("0.01"))
        except InvalidOperation as error:
            raise ValidationError("transaction amount must be numeric") from error

    @staticmethod
    def _transaction_dict(
        transaction: Transaction, account: Account | None = None
    ) -> dict[str, Any]:
        result = {
            "transaction_id": transaction.transaction_id,
            "account_id": transaction.account_id,
            "transaction_date": transaction.transaction_date.isoformat(),
            "spending_category": transaction.spending_category,
            "payment_channel": transaction.payment_channel,
            "transaction_type": transaction.transaction_type,
            "transaction_amount": format(transaction.transaction_amount, "f"),
        }
        if account is not None:
            result["account_balance"] = format(account.account_balance, "f")
        return result
