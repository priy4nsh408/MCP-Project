"""FastMCP server exposing read-only banking tools.

FastMCP derives each tool's JSON input schema from the Python type hints and
its description from the docstring, so a tool here is just a typed function.
Every tool opens its own short-lived database session, never commits, and
converts domain errors into MCP tool errors that carry a stable error code.
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from functools import wraps
from typing import Any, TypeVar

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from sqlalchemy.exc import SQLAlchemyError

from database.connection import session_factory
from repositories.account_repository import AccountRepository
from repositories.customer_repository import CustomerRepository
from repositories.transaction_repository import TransactionRepository
from services.account_service import AccountService
from services.customer_service import CustomerService
from services.errors import BankingError
from services.transaction_service import TransactionService
from services.validation import MAX_PAGE_SIZE


logger = logging.getLogger("banking-read-server")

mcp = FastMCP(
    "Banking Read Server",
    instructions=(
        "Read-only banking data tools. No tool on this server changes data. "
        "Amounts are decimal strings. Text filters are case-insensitive. "
        f"List tools return at most {MAX_PAGE_SIZE} rows per call; use offset "
        "to page."
    ),
)

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

Result = TypeVar("Result")


@contextmanager
def service_bundle() -> Iterator[tuple[CustomerService, AccountService, TransactionService]]:
    # The session is closed without commit, so anything a tool did by mistake
    # is rolled back: the read path cannot persist changes.
    with session_factory() as session:
        customer_repository = CustomerRepository(session)
        account_repository = AccountRepository(session)
        transaction_repository = TransactionRepository(session)
        yield (
            CustomerService(
                customer_repository, account_repository, transaction_repository
            ),
            AccountService(account_repository, transaction_repository),
            TransactionService(
                transaction_repository, account_repository, customer_repository
            ),
        )


def read_tool(function: Callable[..., Result]) -> Callable[..., Result]:
    """Register a read-only tool and map failures to clean MCP tool errors."""

    @wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Result:
        try:
            return function(*args, **kwargs)
        except BankingError as error:
            raise ToolError(f"{error.code}: {error}") from error
        except SQLAlchemyError as error:
            logger.exception("database failure in read tool %s", function.__name__)
            raise ToolError("DATABASE_ERROR: the banking database is unavailable") from error

    return mcp.tool(annotations=READ_ONLY)(wrapper)


def _decimal(value: Decimal) -> str:
    return format(value, "f")


def _parse_date(value: str, field_name: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except (AttributeError, ValueError) as error:
        raise ToolError(f"VALIDATION_ERROR: {field_name} must use YYYY-MM-DD") from error


def _customer_dict(customer: Any) -> dict[str, Any]:
    return {
        "customer_id": customer.customer_id,
        "customer_name": customer.customer_name,
        "branch": customer.branch,
    }


def _account_dict(account: Any) -> dict[str, Any]:
    return {
        "account_id": account.account_id,
        "customer_id": account.customer_id,
        "account_type": account.account_type,
        "account_balance": _decimal(account.account_balance),
    }


def _transaction_dict(transaction: Any) -> dict[str, Any]:
    return {
        "transaction_id": transaction.transaction_id,
        "account_id": transaction.account_id,
        "transaction_date": transaction.transaction_date.isoformat(),
        "spending_category": transaction.spending_category,
        "payment_channel": transaction.payment_channel,
        "transaction_type": transaction.transaction_type,
        "transaction_amount": _decimal(transaction.transaction_amount),
    }


def _summary_dict(summary: Any) -> dict[str, Any]:
    transaction_summary = summary.transaction_summary
    return {
        "transaction_count": transaction_summary.transaction_count,
        "debit_count": transaction_summary.debit_count,
        "credit_count": transaction_summary.credit_count,
        "debit_total": _decimal(transaction_summary.debit_total),
        "credit_total": _decimal(transaction_summary.credit_total),
        "average_amount": _decimal(transaction_summary.average_amount),
    }


@read_tool
def get_customer(
    customer_id: int | None = None,
    name: str | None = None,
    branch: str | None = None,
    limit: int | None = None,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Return one customer by customer_id, or a list of customers whose name
    contains `name` and/or whose branch equals `branch`. Read-only."""
    if customer_id is not None and any(
        value is not None for value in (name, branch, limit)
    ):
        raise ToolError("VALIDATION_ERROR: customer_id cannot be combined with filters")
    if customer_id is None and name is None and branch is None:
        raise ToolError("VALIDATION_ERROR: customer_id, name, or branch is required")
    with service_bundle() as (customer_service, _, _):
        if customer_id is not None:
            return _customer_dict(customer_service.get_customer(customer_id))
        customers = customer_service.find_customers(
            name=name, branch=branch, limit=limit
        )
        return [_customer_dict(customer) for customer in customers]


@read_tool
def get_customer_accounts(
    customer_id: int, account_type: str | None = None, limit: int | None = None
) -> list[dict[str, Any]]:
    """Return a customer's accounts, optionally filtered by account_type
    (Savings, Current or Salary). Read-only."""
    with service_bundle() as (customer_service, _, _):
        return [
            _account_dict(account)
            for account in customer_service.get_customer_accounts(
                customer_id, account_type=account_type, limit=limit
            )
        ]


@read_tool
def get_account(account_id: int) -> dict[str, Any]:
    """Return one account by ID, including its current balance. Read-only."""
    with service_bundle() as (_, account_service, _):
        return _account_dict(account_service.get_account(account_id))


@read_tool
def get_account_transactions(
    account_id: int,
    limit: int = 100,
    offset: int = 0,
    transaction_type: str | None = None,
    spending_category: str | None = None,
    payment_channel: str | None = None,
) -> list[dict[str, Any]]:
    """Return an account's transactions oldest first, filtered by type
    (Debit/Credit), spending_category or payment_channel. Read-only."""
    with service_bundle() as (_, _, transaction_service):
        return [
            _transaction_dict(transaction)
            for transaction in transaction_service.get_account_transactions(
                account_id,
                limit=limit,
                offset=offset,
                transaction_type=transaction_type,
                spending_category=spending_category,
                payment_channel=payment_channel,
            )
        ]


@read_tool
def get_customer_transactions(
    customer_id: int,
    limit: int = 100,
    offset: int = 0,
    transaction_type: str | None = None,
    spending_category: str | None = None,
    payment_channel: str | None = None,
) -> list[dict[str, Any]]:
    """Return transactions across all of a customer's accounts, oldest first,
    with the same filters and pagination as get_account_transactions. Read-only."""
    with service_bundle() as (_, _, transaction_service):
        return [
            _transaction_dict(transaction)
            for transaction in transaction_service.get_customer_transactions(
                customer_id,
                limit=limit,
                offset=offset,
                transaction_type=transaction_type,
                spending_category=spending_category,
                payment_channel=payment_channel,
            )
        ]


@read_tool
def transaction_summary(
    start_date: str, end_date: str, transaction_type: str | None = None
) -> dict[str, Any]:
    """Return transaction count and totals for an inclusive YYYY-MM-DD date
    range across all accounts, optionally for Debit or Credit only. Read-only."""
    parsed_start = _parse_date(start_date, "start_date")
    parsed_end = _parse_date(end_date, "end_date")
    with service_bundle() as (_, _, transaction_service):
        summary = transaction_service.get_transaction_summary(
            parsed_start, parsed_end, transaction_type=transaction_type
        )
    return {
        **summary,
        "total_transaction_amount": _decimal(summary["total_transaction_amount"]),
        "by_transaction_type": {
            kind: {
                "transaction_count": values["transaction_count"],
                "total_transaction_amount": _decimal(
                    values["total_transaction_amount"]
                ),
            }
            for kind, values in summary["by_transaction_type"].items()
        },
    }


@read_tool
def get_account_summary(account_id: int) -> dict[str, Any]:
    """Return balance, debit/credit totals, average amount and the top five
    spending categories for one account. Read-only."""
    with service_bundle() as (_, account_service, _):
        summary = account_service.get_account_summary(account_id)
        return {
            "account_id": summary.account_id,
            "customer_id": summary.customer_id,
            "account_type": summary.account_type,
            "account_balance": _decimal(summary.account_balance),
            "transaction_summary": _summary_dict(summary),
            "top_spending_categories": [
                {
                    "category": category.category,
                    "debit_total": _decimal(category.debit_total),
                }
                for category in summary.top_spending_categories
            ],
        }


@read_tool
def get_customer_summary(customer_id: int) -> dict[str, Any]:
    """Return customer identity, account count, total balance and activity
    totals across all of the customer's accounts. Read-only."""
    with service_bundle() as (customer_service, _, _):
        summary = customer_service.get_customer_summary(customer_id)
        return {
            "customer_id": summary.customer_id,
            "customer_name": summary.customer_name,
            "branch": summary.branch,
            "account_count": summary.account_count,
            "total_balance": _decimal(summary.total_balance),
            "transaction_summary": _summary_dict(summary),
        }


def main() -> None:
    logging.basicConfig(level=logging.WARNING)  # stderr; stdout is JSON-RPC
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
