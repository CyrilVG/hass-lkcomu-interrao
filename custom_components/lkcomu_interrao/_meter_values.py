"""Pure helpers for cumulative electricity readings."""
import math


def valid_reading(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def monotonic_reading(today, last, previous):
    """Prefer the newest reading; never turn missing data or regression into consumption.

    Some API adapters substitute zero for an absent last reading. Treat such a
    fallback as unknown, while accepting an explicit zero in today's reading.
    """
    today, last, previous = map(valid_reading, (today, last, previous))
    if last == 0:
        last = None
    values = [v for v in (today, last) if v is not None]
    if not values:
        return None
    value = max(values)
    if previous is not None and value < previous:
        return None
    return value
