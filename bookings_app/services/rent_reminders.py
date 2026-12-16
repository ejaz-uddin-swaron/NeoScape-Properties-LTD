import calendar
from datetime import date


def get_clamped_due_date(year: int, month: int, due_day: int) -> date:
    """Return a valid due date for the given month, clamping due_day into [1, last_day]."""
    last_day = calendar.monthrange(year, month)[1]
    safe_due_day = max(1, min(due_day, last_day))
    return date(year, month, safe_due_day)


def get_candidate_due_dates(due_day: int, reference_date: date) -> list[date]:
    """
    Return clamped candidate due dates for the previous, current, and next
    calendar months relative to reference_date in chronological order.
    """
    year = reference_date.year
    month = reference_date.month

    if month == 1:
        prev_year, prev_month = year - 1, 12
    else:
        prev_year, prev_month = year, month - 1

    if month == 12:
        next_year, next_month = year + 1, 1
    else:
        next_year, next_month = year, month + 1

    candidates = [
        get_clamped_due_date(prev_year, prev_month, due_day),
        get_clamped_due_date(year, month, due_day),
        get_clamped_due_date(next_year, next_month, due_day),
    ]
    return list(dict.fromkeys(candidates))


def is_cycle_paid(payment_history, due_date: date) -> bool:
    """Return True if a paid RentPayment exists for the given due_date's billing month."""
    return any(
        p.due_date.year == due_date.year
        and p.due_date.month == due_date.month
        and p.status == 'paid'
        for p in payment_history
    )
