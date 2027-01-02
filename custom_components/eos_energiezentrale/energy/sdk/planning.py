"""Who sets up and feeds EOS: this integration (``own``), nobody here (``keep``) or another tool (``external``)."""

EOS_PLANNING_OPTION = 'eos_planning'
EOS_PLANNINGS = ('own', 'keep', 'external')
# Only with ``keep``: the vehicle goal (target, departure) and the vehicle SoC are sent to EOS.
VEHICLE_GOALS_OPTION = 'eos_vehicle_goals'


def planning_mode(options):
    """The mode of ``options``; anything unknown counts as the default."""
    mode = (options or {}).get(EOS_PLANNING_OPTION)
    return mode if mode in EOS_PLANNINGS else 'own'


def external_planning(options):
    """True when the EOS configuration is not this integration's: it is neither set up nor changed from here."""
    return planning_mode(options) != 'own'


def vehicle_goals(options):
    """Whether this integration sends the vehicle goal: always with ``own``, with ``keep`` only when switched on."""
    mode = planning_mode(options)
    return mode == 'own' or mode == 'keep' and (options or {}).get(VEHICLE_GOALS_OPTION) is True
