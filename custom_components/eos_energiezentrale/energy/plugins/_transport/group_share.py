"""What the share of a storage in a group means for one that keeps its limits until they are changed.

In self-consumption a group hands out the present need of the house, or its surplus, to its storages, every few seconds
anew. A storage that regulates the common meter itself needs no such number: taken as a limit, it cuts off power as soon
as the house needs more, until the next command.
"""
from math import inf

# Room for the share of a surplus, at least in W and as a part of it: it neither cuts off PV nor is written each time.
ROOM_W, ROOM_SHARE = 200, .2


def allowed(command):
    """The charging and discharging power (W) a command allows, and whether the former is a share of a surplus.

    A share that is just what this storage has to deliver or to take is no limit. For charging the need is told for the
    whole group, so that a smaller share cannot be told apart from what the plan allows. A storage on its own may
    mostly do both, or more than is needed; a group gets one direction at a time.
    """
    charge, need = command.charge_w, command.net_demand_w
    discharge = 0 if command.mode in ('block_discharge', 'grid_charge') else command.discharge_w
    if not need or command.charge_w and command.discharge_w:
        return charge, discharge, False
    if need > 0:
        return charge, inf if abs(need - discharge) <= 1 else discharge, False
    return inf if abs(need + charge) <= 1 else charge, discharge, -need > charge


def with_room(watts, before):
    """The limit (W) for the share of a surplus; the one of ``before``, None without one, as long as it fits."""
    if not watts:
        return watts
    room = max(ROOM_W, watts * ROOM_SHARE)
    return before if before and watts <= before <= watts + 2 * room else watts + room
