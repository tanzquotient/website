from datetime import date
from decimal import Decimal

# datetime is a subclass of date
SortKey = str | float | Decimal | date


class Cell(str):
    """A table value that is displayed as text but sorted by ``sort_key``."""

    sort_key: SortKey

    def __new__(cls, display, sort_key: SortKey):
        cell = super().__new__(cls, display)
        cell.sort_key = sort_key
        return cell
