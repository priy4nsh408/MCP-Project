from decimal import Decimal

from repositories.account_repository import AccountRepository
from repositories.customer_repository import CustomerRepository
from repositories.transaction_repository import TransactionRepository

from .dtos import CustomerSummary
from .errors import CustomerNotFoundError
from .totals import summarize_transactions
from .validation import clean_filter, validate_pagination


class CustomerService:
    def __init__(
        self,
        customer_repository: CustomerRepository,
        account_repository: AccountRepository,
        transaction_repository: TransactionRepository,
    ) -> None:
        self.customer_repository = customer_repository
        self.account_repository = account_repository
        self.transaction_repository = transaction_repository

    def get_customer(self, customer_id: int):
        customer = self.customer_repository.get_customer(customer_id)
        if customer is None:
            raise CustomerNotFoundError(f"Customer {customer_id} was not found")
        return customer

    def find_customers(
        self,
        name: str | None = None,
        branch: str | None = None,
        limit: int | None = None,
    ):
        name = clean_filter(name, "customer name")
        branch = clean_filter(branch, "branch")
        validate_pagination(limit, 0)
        return self.customer_repository.search_customers(
            name=name, branch=branch, limit=limit
        )

    def find_customers_by_name(self, name: str):
        return self.find_customers(name=name)

    def get_customer_accounts(
        self, customer_id: int, account_type: str | None = None, limit: int | None = None
    ):
        self.get_customer(customer_id)
        validate_pagination(limit, 0)
        account_type = clean_filter(account_type, "account_type")
        if account_type is None and limit is None:
            return self.account_repository.get_customer_accounts(customer_id)
        return self.account_repository.search_accounts(
            customer_id=customer_id, account_type=account_type, limit=limit
        )

    def get_customer_summary(self, customer_id: int) -> CustomerSummary:
        customer = self.get_customer(customer_id)
        accounts = self.account_repository.get_customer_accounts(customer_id)
        transactions = self.transaction_repository.get_customer_transactions(customer_id)
        total_balance = sum(
            (account.account_balance for account in accounts), Decimal("0.00")
        )
        return CustomerSummary(
            customer_id=customer.customer_id,
            customer_name=customer.customer_name,
            branch=customer.branch,
            account_count=len(accounts),
            total_balance=total_balance,
            transaction_summary=summarize_transactions(transactions),
        )

    validate_pagination = staticmethod(validate_pagination)