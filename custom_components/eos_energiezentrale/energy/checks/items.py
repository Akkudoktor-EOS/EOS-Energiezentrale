"""What the checks of the plant report: one item per check and subject, plus money tips.

Every check ends in one of three states: something to look at (``finding``), in order (``ok``) or not checkable
(``unknown``, always with the reason as code). "Not checkable" is never counted as "in order".
"""
from dataclasses import dataclass, field
from datetime import date

FINDING, OK, UNKNOWN = 'finding', 'ok', 'unknown'
WARNING, INFO = 'warning', 'info'
# Money is only shown as a range, and not at all below this many euros a year.
MONEY_SPREAD = .3
MIN_EUR_PER_YEAR = 20.
# A change found again may be estimated some days earlier or later; within this distance it is the same one.
SAME_CHANGE_DAYS = 21


@dataclass(frozen=True)
class Item:
    # The number of the check, for example 'S5'.
    check: str
    state: str
    # What was seen, or for UNKNOWN why nothing could be checked.
    code: str
    severity: str = INFO
    # The name of the sensor or system the item is about, empty for the plant as a whole.
    subject: str = ''
    numbers: dict = field(default_factory=dict)
    chart: dict | None = None
    # Findings only: stays the same while the finding stays the same, for "that is how it is here".
    signature: str = ''
    # The key of the system an item belongs to, for its card and the other checks; it stays in the backend.
    system: str = ''

    def to_dict(self):
        return {'check': self.check, 'state': self.state, 'code': self.code, 'severity': self.severity,
                'subject': self.subject, 'numbers': dict(self.numbers), 'chart': self.chart,
                'signature': self.signature}


@dataclass(frozen=True)
class Tip:
    # 'standby' (less consumption around the clock) or 'battery_import' (grid draw despite a charged battery).
    code: str
    numbers: dict

    def to_dict(self):
        return {'code': self.code, 'numbers': dict(self.numbers)}


def finding(check, code, signature, severity=INFO, subject='', chart=None, numbers=None, system=''):
    return Item(check, FINDING, code, severity, subject, numbers or {}, chart, signature, system)


def fine(check, code, **numbers):
    return Item(check, OK, code, numbers=numbers)


def unknown(check, reason, subject='', system=''):
    return Item(check, UNKNOWN, reason, subject=subject, system=system)


def change_of(signature):
    """``(what, day)`` of the signature of a change; ``(signature, None)`` for one that names no day."""
    what, _, day = signature.rpartition(':')
    try:
        return what, date.fromisoformat(day)
    except ValueError:
        return signature, None


def same_finding(signature, other):
    """Whether two signatures stand for the same finding: equal ones, or a change of the same system at about the same
    day."""
    what, day = change_of(signature)
    if day is None:
        return signature == other
    found, when = change_of(other)
    return found == what and when is not None and abs((day - when).days) <= SAME_CHANGE_DAYS


def dismissed_finding(signature, dismissed):
    """Whether the person said that this finding is how it is here."""
    return any(same_finding(signature, other) for other in dismissed or ())


def money(kwh_per_year, price):
    """``{'eur_low', 'eur_high'}`` of a yearly energy at a price in EUR/kWh; None without price or below the
    smallest amount that is shown."""
    if price is None or price <= 0 or kwh_per_year * price < MIN_EUR_PER_YEAR:
        return None
    value = kwh_per_year * price
    return {'eur_low': round(value * (1 - MONEY_SPREAD)), 'eur_high': round(value * (1 + MONEY_SPREAD))}
