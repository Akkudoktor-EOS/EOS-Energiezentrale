"""Who plans in EOS: this integration (``own``) or another tool (``external``)."""

EOS_PLANNING_OPTION = 'eos_planning'
EOS_PLANNINGS = ('own', 'external')


def external_planning(options):
    """True when another tool feeds and plans EOS; the integration then only reads the plan."""
    return (options or {}).get(EOS_PLANNING_OPTION) == 'external'
