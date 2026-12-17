from .errors import ValidationError


MAX_PAGE_SIZE = 500
TRANSACTION_TYPES = ("Debit", "Credit")


def validate_pagination(limit: int | None, offset: int = 0) -> None:
    if limit is not None and limit <= 0:
        raise ValidationError("limit must be greater than zero")
    if limit is not None and limit > MAX_PAGE_SIZE:
        raise ValidationError(f"limit must not exceed {MAX_PAGE_SIZE}")
    if offset < 0:
        raise ValidationError("offset must not be negative")


def clean_filter(value: str | None, field_name: str) -> str | None:
    """Strip an optional text filter; reject one that is present but blank."""
    if value is None:
        return None
    if not value.strip():
        raise ValidationError(f"{field_name} must not be blank")
    return value.strip()


def normalize_transaction_type(value: str | None) -> str | None:
    """Accept 'debit', 'DEBIT', ' Debit ' and return the stored 'Debit'."""
    value = clean_filter(value, "transaction_type")
    if value is None:
        return None
    value = value.capitalize()
    if value not in TRANSACTION_TYPES:
        raise ValidationError("transaction_type must be Debit or Credit")
    return value
