"""Low-level MCP server exposing the banking write operations.

Built on ``mcp.server.lowlevel.Server`` so every step is explicit: the tool
list and JSON schemas are written by hand, arguments are parsed and validated
here, and every call is authenticated against Admin_details before the write
service runs. Errors come back as ``isError`` results carrying a stable error
code in ``structuredContent``, never as Python tracebacks.
"""

import asyncio
import json
import logging
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import mcp.server.stdio
import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions

from database.connection import session_factory, sync_sequences
from security.authentication import authenticate
from services.errors import BankingError, ValidationError
from services.write_service import TRANSACTION_TYPES, WriteService


SERVER_NAME = "banking-write-server"
SERVER_VERSION = "0.2.0"

# stdout carries JSON-RPC; diagnostics must go to stderr.
logger = logging.getLogger(SERVER_NAME)

server = Server("Banking Write Server", version=SERVER_VERSION)
write_service = WriteService(session_factory)


_CREDENTIAL_PROPERTIES: dict[str, Any] = {
    "email": {
        "type": "string",
        "format": "email",
        "description": "Admin email registered in Admin_details.",
    },
    "password": {
        "type": "string",
        "format": "password",
        "description": "Admin password. Never logged or audited.",
    },
}

_FIELD_PROPERTIES: dict[str, Any] = {
    "account_id": {"type": "integer", "minimum": 1},
    "transaction_id": {"type": "integer", "minimum": 1},
    "transaction_date": {
        "type": "string",
        "format": "date",
        "description": "ISO date, YYYY-MM-DD.",
    },
    "spending_category": {"type": "string", "minLength": 1, "maxLength": 100},
    "payment_channel": {"type": "string", "minLength": 1, "maxLength": 100},
    "transaction_type": {"type": "string", "enum": list(TRANSACTION_TYPES)},
    "transaction_amount": {
        "type": "number",
        "exclusiveMinimum": 0,
        "description": "Positive amount with at most two decimal places.",
    },
    "confirmation": {
        "type": "string",
        "description": "Must be exactly CONFIRM_DELETE.",
    },
}


def _schema(fields: list[str], required: list[str]) -> dict[str, Any]:
    """Build a closed JSON schema holding only the fields a tool accepts."""
    properties = {name: _FIELD_PROPERTIES[name] for name in fields}
    properties.update(_CREDENTIAL_PROPERTIES)
    return {
        "type": "object",
        "properties": properties,
        "required": [*required, "email", "password"],
        "additionalProperties": False,
    }


_UPDATABLE_FIELDS = [
    "transaction_date",
    "spending_category",
    "payment_channel",
    "transaction_type",
    "transaction_amount",
]

TOOLS: list[types.Tool] = [
    types.Tool(
        name="create_transaction",
        description=(
            "Create one transaction and apply it to the account balance "
            "(Credit adds, Debit subtracts). Requires writer or admin role."
        ),
        inputSchema=_schema(
            ["account_id", *_UPDATABLE_FIELDS],
            ["account_id", *_UPDATABLE_FIELDS],
        ),
        annotations=types.ToolAnnotations(
            title="Create transaction",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    ),
    types.Tool(
        name="update_transaction",
        description=(
            "Update only the supplied fields of one transaction and adjust the "
            "account balance by the difference. Requires writer or admin role."
        ),
        inputSchema=_schema(["transaction_id", *_UPDATABLE_FIELDS], ["transaction_id"]),
        annotations=types.ToolAnnotations(
            title="Update transaction",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    types.Tool(
        name="delete_transaction",
        description=(
            "Permanently delete one transaction and reverse its effect on the "
            "account balance. Requires admin role and confirmation='CONFIRM_DELETE'."
        ),
        inputSchema=_schema(
            ["transaction_id", "confirmation"], ["transaction_id", "confirmation"]
        ),
        annotations=types.ToolAnnotations(
            title="Delete transaction",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    ),
]
TOOL_NAMES = {tool.name for tool in TOOLS}


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return TOOLS


def _error_result(error: BankingError) -> types.CallToolResult:
    payload = {"error": {"code": error.code, "message": str(error)}}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload))],
        structuredContent=payload,
        isError=True,
    )


# ------------------------------------------------------------ argument parsing
def _present(arguments: dict[str, Any], name: str) -> bool:
    """A field counts as supplied only when it is present and not null.

    LLM clients often send ``null`` for fields they mean to leave alone.
    """
    return arguments.get(name) is not None


def _required(arguments: dict[str, Any], name: str) -> Any:
    if not _present(arguments, name):
        raise ValidationError(f"{name} is required")
    return arguments[name]


def _parse_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{name} must be an integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float) and value.is_integer():
        parsed = int(value)
    elif isinstance(value, str) and value.strip().lstrip("+").isdigit():
        parsed = int(value.strip())
    else:
        raise ValidationError(f"{name} must be an integer")
    if parsed <= 0:
        raise ValidationError(f"{name} must be a positive integer")
    return parsed


def _parse_date(value: Any) -> date:
    if not isinstance(value, str):
        raise ValidationError("transaction_date must be an ISO date string")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as error:
        raise ValidationError("transaction_date must use YYYY-MM-DD") from error


def _parse_amount(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValidationError("transaction_amount must be numeric")
    try:
        # str() keeps 10.25 as Decimal("10.25") instead of its binary float value.
        amount = Decimal(str(value).strip())
    except InvalidOperation as error:
        raise ValidationError("transaction_amount must be numeric") from error
    if not amount.is_finite():
        raise ValidationError("transaction_amount must be numeric")
    return amount


def _parse_text(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")
    return value


def _optional(arguments: dict[str, Any], name: str, parser) -> Any:
    return parser(arguments[name]) if _present(arguments, name) else None


# ------------------------------------------------------------------ dispatch
def _create(principal, arguments: dict[str, Any]) -> dict[str, Any]:
    return write_service.create_transaction(
        principal,
        account_id=_parse_int(_required(arguments, "account_id"), "account_id"),
        transaction_date=_parse_date(_required(arguments, "transaction_date")),
        spending_category=_parse_text(
            _required(arguments, "spending_category"), "spending_category"
        ),
        payment_channel=_parse_text(
            _required(arguments, "payment_channel"), "payment_channel"
        ),
        transaction_type=_parse_text(
            _required(arguments, "transaction_type"), "transaction_type"
        ),
        transaction_amount=_parse_amount(_required(arguments, "transaction_amount")),
    )


def _update(principal, arguments: dict[str, Any]) -> dict[str, Any]:
    if "account_id" in arguments:
        raise ValidationError(
            "account_id cannot be changed; delete and re-create the transaction"
        )
    return write_service.update_transaction(
        principal,
        transaction_id=_parse_int(
            _required(arguments, "transaction_id"), "transaction_id"
        ),
        transaction_date=_optional(arguments, "transaction_date", _parse_date),
        spending_category=_optional(
            arguments, "spending_category",
            lambda value: _parse_text(value, "spending_category"),
        ),
        payment_channel=_optional(
            arguments, "payment_channel",
            lambda value: _parse_text(value, "payment_channel"),
        ),
        transaction_type=_optional(
            arguments, "transaction_type",
            lambda value: _parse_text(value, "transaction_type"),
        ),
        transaction_amount=_optional(arguments, "transaction_amount", _parse_amount),
    )


def _delete(principal, arguments: dict[str, Any]) -> dict[str, Any]:
    confirmation = arguments.get("confirmation")
    return write_service.delete_transaction(
        principal,
        transaction_id=_parse_int(
            _required(arguments, "transaction_id"), "transaction_id"
        ),
        confirmation=confirmation if isinstance(confirmation, str) else None,
    )


_HANDLERS = {
    "create_transaction": _create,
    "update_transaction": _update,
    "delete_transaction": _delete,
}


@server.call_tool(validate_input=False)
async def handle_call_tool(
    name: str, arguments: dict[str, Any] | None
) -> dict[str, Any] | types.CallToolResult:
    # Input is validated here rather than by the SDK's JSON-schema check so
    # that every failure carries one of our stable error codes.
    arguments = dict(arguments or {})
    try:
        handler = _HANDLERS.get(name)
        if handler is None:
            raise ValidationError(f"unknown write tool: {name}")
        principal = authenticate(
            arguments.pop("email", None),
            arguments.pop("password", None),
            write_service.session_factory,
        )
        # Database work is synchronous; keep the event loop responsive.
        return await asyncio.to_thread(handler, principal, arguments)
    except BankingError as error:
        return _error_result(error)
    except Exception:
        logger.exception("unexpected failure in write tool %s", name)
        return _error_result(ValidationError("unexpected write request failure"))


async def run() -> None:
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name=SERVER_NAME,
                server_version=SERVER_VERSION,
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO)  # basicConfig logs to stderr
    try:
        # Repairs databases imported before sequence syncing existed.
        sync_sequences()
    except Exception:
        logger.exception("could not synchronize ID sequences")
    asyncio.run(run())


if __name__ == "__main__":
    main()
