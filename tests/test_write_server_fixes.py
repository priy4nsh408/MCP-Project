"""Regression tests for the write-server fixes."""

import asyncio
import os
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.base import Base
from database.models import Account, AuditLog, Transaction
from security.authentication import _password_matches, hash_password
from security.create_admin import upsert_admin
from services.write_service import WriteService
from servers import write_server
from tests.test_write_server import build_write_session_factory, call_tool


NEW_DEBIT = {
    "account_id": 10,
    "transaction_date": "2025-02-01",
    "spending_category": "Dining",
    "payment_channel": "UPI",
    "transaction_type": "Debit",
    "transaction_amount": 10.25,
}


@pytest.fixture
def factory(monkeypatch):
    factory = build_write_session_factory()
    monkeypatch.setattr(write_server, "write_service", WriteService(factory))
    monkeypatch.setenv("BANKING_WRITE_ROLE", "admin")
    return factory


def balance(factory, account_id: int = 10) -> Decimal:
    with factory() as session:
        return session.get(Account, account_id).account_balance


def error_code(result) -> str:
    return result.structuredContent["error"]["code"]


def test_writes_keep_account_balance_consistent(factory) -> None:
    created = call_tool("create_transaction", dict(NEW_DEBIT))
    assert created["account_balance"] == "89.75"
    assert balance(factory) == Decimal("89.75")

    updated = call_tool(
        "update_transaction",
        {"transaction_id": created["transaction_id"], "transaction_type": "credit"},
    )
    assert updated["transaction_type"] == "Credit"
    assert balance(factory) == Decimal("110.25")

    call_tool(
        "delete_transaction",
        {"transaction_id": created["transaction_id"], "confirmation": "CONFIRM_DELETE"},
    )
    assert balance(factory) == Decimal("100.00")


def test_debit_larger_than_balance_is_rejected_and_rolled_back(factory) -> None:
    result = call_tool("create_transaction", {**NEW_DEBIT, "transaction_amount": 500})
    assert error_code(result) == "INSUFFICIENT_FUNDS"
    assert balance(factory) == Decimal("100.00")
    with factory() as session:
        assert session.scalars(select(Transaction)).all()[-1].transaction_id == 100


def test_null_fields_in_update_are_left_unchanged(factory) -> None:
    updated = call_tool(
        "update_transaction",
        {
            "transaction_id": 100,
            "transaction_amount": 30,
            "spending_category": None,
            "payment_channel": None,
            "transaction_date": None,
        },
    )
    assert updated["spending_category"] == "Groceries"
    assert updated["payment_channel"] == "UPI"
    assert updated["transaction_amount"] == "30.00"
    # Debit grew from 25.50 to 30.00, so 4.50 more leaves the account.
    assert balance(factory) == Decimal("95.50")


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({**NEW_DEBIT, "transaction_amount": 1.005}, "two decimal places"),
        ({**NEW_DEBIT, "transaction_amount": True}, "numeric"),
        ({**NEW_DEBIT, "transaction_amount": "NaN"}, "numeric"),
        ({**NEW_DEBIT, "transaction_amount": -4}, "positive"),
        ({**NEW_DEBIT, "account_id": 10.5}, "integer"),
        ({**NEW_DEBIT, "account_id": "ten"}, "integer"),
        ({**NEW_DEBIT, "transaction_type": "Refund"}, "Debit or Credit"),
        ({**NEW_DEBIT, "spending_category": "   "}, "blank"),
        ({**NEW_DEBIT, "transaction_date": "01/02/2025"}, "YYYY-MM-DD"),
        ({k: v for k, v in NEW_DEBIT.items() if k != "payment_channel"}, "required"),
    ],
)
def test_create_rejects_invalid_arguments(factory, arguments, message) -> None:
    result = call_tool("create_transaction", arguments)
    assert error_code(result) == "VALIDATION_ERROR"
    assert message in result.structuredContent["error"]["message"]


def test_update_rejects_account_change(factory) -> None:
    result = call_tool("update_transaction", {"transaction_id": 100, "account_id": 11})
    assert error_code(result) == "VALIDATION_ERROR"


def test_unknown_tool_is_reported_before_authentication(factory) -> None:
    result = asyncio.run(write_server.handle_call_tool("drop_table", {}))
    assert error_code(result) == "VALIDATION_ERROR"
    assert "unknown write tool" in result.structuredContent["error"]["message"]


def test_unknown_role_is_refused(factory, monkeypatch) -> None:
    monkeypatch.setenv("BANKING_WRITE_ROLE", "superuser")
    assert error_code(call_tool("create_transaction", dict(NEW_DEBIT))) == "AUTHENTICATION_FAILED"


def test_missing_admin_table_gives_clear_error(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    monkeypatch.setattr(
        write_server, "write_service", WriteService(sessionmaker(bind=engine))
    )
    monkeypatch.setenv("BANKING_WRITE_ROLE", "admin")
    result = call_tool("create_transaction", dict(NEW_DEBIT))
    assert error_code(result) == "AUTHENTICATION_FAILED"
    assert "not configured" in result.structuredContent["error"]["message"]


def test_authorization_failures_are_audited(factory, monkeypatch) -> None:
    monkeypatch.setenv("BANKING_WRITE_ROLE", "writer")
    result = call_tool(
        "delete_transaction", {"transaction_id": 100, "confirmation": "CONFIRM_DELETE"}
    )
    assert error_code(result) == "UNAUTHORIZED_OPERATION"
    with factory() as session:
        audit = session.scalars(select(AuditLog)).one()
        assert audit.status == "FAILED"
        assert "UNAUTHORIZED_OPERATION" in audit.new_value
        assert "admin-password" not in (audit.new_value or "")


def test_tool_schemas_only_expose_their_own_fields() -> None:
    tools = {tool.name: tool for tool in asyncio.run(write_server.list_tools())}
    create = tools["create_transaction"].inputSchema
    update = tools["update_transaction"].inputSchema
    delete = tools["delete_transaction"].inputSchema
    assert create["additionalProperties"] is False
    assert "transaction_id" not in create["properties"]
    assert "account_id" not in update["properties"]
    assert set(delete["properties"]) == {
        "transaction_id", "confirmation", "email", "password"
    }
    assert tools["delete_transaction"].annotations.destructiveHint is True


def test_hashed_admin_passwords(factory) -> None:
    upsert_admin("ops@example.com", "s3cret-pass", factory)
    with factory() as session:
        from database.models import AdminDetail

        stored = session.get(AdminDetail, "ops@example.com").password
    assert stored.startswith("pbkdf2_sha256$") and "s3cret-pass" not in stored
    assert _password_matches(stored, "s3cret-pass")
    assert not _password_matches(stored, "wrong")
    assert not _password_matches(hash_password("x"), "y")

    created = call_tool(
        "create_transaction",
        {**NEW_DEBIT, "email": "ops@example.com", "password": "s3cret-pass"},
    )
    assert created["account_id"] == 10


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to run against a throwaway PostgreSQL database",
)
def test_postgres_sequences_are_synced_after_explicit_ids() -> None:
    from datetime import date

    from database.connection import sync_sequences
    from database.models import Customer

    engine = create_engine(os.environ["TEST_POSTGRES_URL"])
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        session.add(Customer(customer_id=1, customer_name="A", branch="Delhi"))
        session.flush()
        session.add(Account(account_id=1, customer_id=1, account_type="Savings",
                            account_balance=Decimal("100")))
        session.flush()
        session.add(Transaction(transaction_id=7, account_id=1,
                                transaction_date=date(2025, 1, 1),
                                spending_category="Dining", payment_channel="UPI",
                                transaction_type="Credit",
                                transaction_amount=Decimal("1")))
    sync_sequences(engine)
    with factory.begin() as session:
        transaction = Transaction(account_id=1, transaction_date=date(2025, 1, 2),
                                  spending_category="Dining", payment_channel="UPI",
                                  transaction_type="Credit",
                                  transaction_amount=Decimal("1"))
        session.add(transaction)
        session.flush()
        assert transaction.transaction_id == 8
    Base.metadata.drop_all(engine)
