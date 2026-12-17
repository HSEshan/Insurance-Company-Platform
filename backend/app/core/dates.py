from datetime import UTC, date, datetime


def business_today() -> date:
    return datetime.now(UTC).date()
