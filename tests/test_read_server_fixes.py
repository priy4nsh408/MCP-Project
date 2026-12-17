"""Regression tests for the read-server fixes (uses the imported dataset)."""

import asyncio

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from servers.read_server import (
    get_account_transactions,
    get_customer,
    get_customer_accounts,
    mcp,
    transaction_summary,
)


def test_filters_are_case_insensitive() -> None:
    lower = get_account_transactions(1, transaction_type="debit", spending_category="groceries")
    exact = get_account_transactions(1, transaction_type="Debit", spending_category="Groceries")
    assert lower and lower == exact
    assert get_customer(branch="delhi", limit=2) == get_customer(branch="Delhi", limit=2)
    assert get_customer_accounts(1, account_type="SAVINGS") == get_customer_accounts(
        1, account_type="Savings"
    )


def test_page_size_is_capped() -> None:
    with pytest.raises(ToolError, match="must not exceed"):
        get_account_transactions(1, limit=100000)


def test_invalid_transaction_type_is_rejected() -> None:
    with pytest.raises(ToolError, match="Debit or Credit"):
        get_account_transactions(1, transaction_type="refund")


def test_like_wildcards_in_names_match_literally() -> None:
    assert get_customer(name="%") == []
    assert get_customer(name="_") == []


def test_bad_dates_are_validation_errors() -> None:
    with pytest.raises(ToolError, match="VALIDATION_ERROR: start_date"):
        transaction_summary("2025-13-01", "2025-01-01")


def test_every_read_tool_is_marked_read_only() -> None:
    tools = asyncio.run(mcp.list_tools())
    assert tools
    assert all(tool.annotations and tool.annotations.readOnlyHint for tool in tools)
