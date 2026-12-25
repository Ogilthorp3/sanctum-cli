"""Python's own words about a date that does not exist. They differ between its versions."""

from __future__ import annotations

import datetime


def why_not(year: int, month: int, day: int) -> str:
    try:
        datetime.date(year, month, day)
    except ValueError as exc:
        return str(exc)
    raise AssertionError(f"{year}-{month}-{day} exists")
