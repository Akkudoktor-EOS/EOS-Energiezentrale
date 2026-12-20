"""Battery failsafe: without a usable plan or SoC the storage runs plain self-consumption.

Nothing here talks to a device. The state only follows its cause (no plan, EOS not reachable,
unknown SoC), so the resulting command stays constant while the cause lasts and the plugin
sees one change in and one change back, instead of toggling with the inverter automatic.
"""
from datetime import datetime, timezone

from ..model.domain import Instruction

# Self-consumption within the minimum and maximum SoC, no grid charge, no export, no peak shaving.
FAILSAFE_ORDER = Instruction(datetime(2000, 1, 1, tzinfo=timezone.utc), 'SELF_CONSUMPTION', 1.0)
STATES = ('off', 'eos_unreachable', 'plan_expired', 'soc_unknown')


def failsafe_state(order, soc, plan_request_failed):
    if order is None:
        return 'eos_unreachable' if plan_request_failed else 'plan_expired'
    return 'soc_unknown' if soc is None else 'off'


def failsafe_inputs(order, soc, minimum):
    """The order and SoC the storage command is computed from. An unknown SoC counts as the
    minimum: never discharge; charging from PV and a planned grid charge still follow."""
    return order or FAILSAFE_ORDER, soc if soc is not None else minimum
