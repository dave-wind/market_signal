"""The single close-to-close price-return definition used by research outcomes."""
from decimal import Decimal
from fractions import Fraction
from math import isfinite


def change(series, start, end):
    return 100 * (series[end] / series[start] - 1)


def verified_days(series, benchmark, sessions, *, blocked_edges=()):
    """Yield only the uninterrupted common prefix. The entry day's incoming edge is unused."""
    for i, day in enumerate(sessions):
        if i and (day <= sessions[i-1] or day in blocked_edges):
            break
        if any(day not in leg or not isfinite(leg[day]) or leg[day] <= 0 for leg in (series, benchmark)):
            break
        yield day


def complete_return(series, benchmark, sessions, *, blocked_edges=()):
    """Callers supply the full exchange calendar, including both endpoints."""
    if not len(sessions) or sum(1 for _ in verified_days(series, benchmark, sessions,
                                                         blocked_edges=blocked_edges)) != len(sessions):
        return None
    return change(series, sessions[0], sessions[-1]), change(benchmark, sessions[0], sessions[-1])


def exact_excess(series, benchmark, sessions):
    """Resolve strict decimal thresholds before display rounding, on a verified path."""
    def growth(leg):
        return Fraction(Decimal(str(leg[sessions[-1]]))) / Fraction(Decimal(str(leg[sessions[0]])))
    return 100 * (growth(series) - growth(benchmark))
