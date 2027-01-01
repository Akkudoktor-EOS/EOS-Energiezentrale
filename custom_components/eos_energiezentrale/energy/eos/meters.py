"""The energy meters of EOS: the ones the Energiezentrale sends and the ones that come from elsewhere.

EOS adds up every meter of an energy (``measurement.*_emr_keys``, which its Home Assistant adapter extends by
the entities it reads). Two meters of the same house therefore count twice, two meters of two solar systems are
right; EOS cannot tell, so the user decides. Whether the Energiezentrale sends an energy is only kept in EOS:
EOS takes a value exactly when its key is in the list.
"""
from dataclasses import dataclass, field
from hashlib import sha256

# Where EOS lists its meters: ``<name>_keys`` as measurements, ``<name>_entity_ids`` what its adapter reads.
SETTINGS = {'solar': 'pv_production_emr', 'grid_import': 'grid_import_emr', 'grid_export': 'grid_export_emr', 'load': 'load_emr'}
PREFIX = 'energiezentrale-'
# 'house' takes the place of 'load' while EOS plans the heat pump itself.
KEYS = {'solar': PREFIX + 'pv-emr', 'grid_import': PREFIX + 'grid-import-emr', 'grid_export': PREFIX + 'grid-export-emr',
        'load': PREFIX + 'load-emr', 'house': PREFIX + 'house-emr'}
# What to do with an energy: the Energiezentrale sends it alone, only the others count it, or nothing changes.
SEND, KEEP, LEAVE = 'send', 'keep', 'leave'
CHOICES = (SEND, KEEP, LEAVE)


@dataclass(frozen=True)
class OwnMeters:
    """What the Energiezentrale can send: the key of each energy and those it measures (None: not known yet)."""
    keys: dict = field(default_factory=dict)
    measured: frozenset | None = None
    # {energy: meters} the user accepted side by side.
    accepted: dict = field(default_factory=dict)


def meter_keys(edition=lambda name: 1, load_meter='', heat_measured=True):
    """{energy: key in EOS}. Another edition (other sources) or another meter of the user is another key, as EOS
    learns from the past of a key. Without the power of the heat pump there is no 'house'."""
    keys = {name: key if edition(name) == 1 else f'{key}-{edition(name)}' for name, key in KEYS.items()
            if name != 'house' or heat_measured}
    if load_meter:
        keys['load'] = keys['house'] = f'{PREFIX}load-meter-{sha256(load_meter.encode()).hexdigest()[:8]}'
    return keys


def heat_planned(configuration):
    """Whether EOS plans a heat pump and adds it to the load itself."""
    rows = (configuration.get('devices') or {}).get('heat_sources')
    return isinstance(rows, dict) and any(isinstance(row, dict) and row.get('enabled') is True for row in rows.values())


def _adapter(configuration):
    """(settings of the Home Assistant adapter of EOS, whether it is on). Off, EOS does not count what it lists."""
    adapter = configuration.get('adapter') or {}
    return adapter.get('homeassistant') or {}, 'HomeAssistant' in (adapter.get('provider') or ())


def _names(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def meter_states(configuration, own=None):
    """{energy: {'state', 'others', 'key', 'available'}} of the configuration of EOS.

    'missing': EOS has no meter. 'own': only the Energiezentrale sends it. 'outdated': EOS still has a former key of
    the Energiezentrale. 'other': it comes from elsewhere. 'parallel': both, EOS adds them up. 'accepted': both, and
    the user said that this is right."""
    own = own or OwnMeters()
    measured, (adapter, reading) = configuration.get('measurement') or {}, _adapter(configuration)
    result = {}
    for name, setting in SETTINGS.items():
        source = 'house' if name == 'load' and heat_planned(configuration) else name
        listed = list(dict.fromkeys([*_names(measured.get(setting + '_keys')),
                                     *(_names(adapter.get(setting + '_entity_ids')) if reading else ())]))
        ours, others = [key for key in listed if key.startswith(PREFIX)], [key for key in listed if not key.startswith(PREFIX)]
        key = own.keys.get(source)
        if ours and others:
            state = 'accepted' if own.accepted.get(name) == sorted(listed) and ours == [key] else 'parallel'
        elif others:
            state = 'other'
        elif ours:
            state = 'own' if ours == [key] else 'outdated'
        else:
            state = 'missing'
        result[name] = {'state': state, 'others': others, 'key': key,
                        'available': key is not None and (own.measured is None or source in own.measured)}
    return result


def default_choice(row):
    """What the setup does without an answer: it takes an empty place and renews its own, but replaces no meter."""
    if row['state'] in ('missing', 'own', 'outdated'):
        return SEND
    # Both count: the former meter was there first.
    return KEEP if row['state'] == 'parallel' else LEAVE


def meter_patch(configuration, own, choices):
    """The changes of the EOS configuration for ``choices`` ({energy: SEND, KEEP or LEAVE}), {} without any."""
    states = meter_states(configuration, own)
    measured, (adapter, _) = configuration.get('measurement') or {}, _adapter(configuration)
    keys, entities = {}, {}
    for name, choice in choices.items():
        row, setting = states[name], SETTINGS[name]
        listed = _names(measured.get(setting + '_keys'))
        if choice == SEND:
            # Without its key (the heat pump EOS plans is not measured) the Energiezentrale only takes back its own.
            wanted = [row['key']] if row['key'] else row['others']
            if row['key'] and _names(adapter.get(setting + '_entity_ids')):
                # Otherwise the adapter of EOS would enter them again.
                entities[setting + '_entity_ids'] = []
        elif choice == KEEP and row['others']:
            wanted = [key for key in listed if not key.startswith(PREFIX)]
        else:
            continue
        if wanted != listed:
            keys[setting + '_keys'] = wanted
    return {**({'measurement': keys} if keys else {}), **({'adapter': {'homeassistant': entities}} if entities else {})}


def adapter_reads(configuration, patch):
    """Whether EOS still reads a meter through its Home Assistant adapter after ``patch``."""
    adapter, reading = _adapter(configuration)
    settings = {**adapter, **(patch.get('adapter') or {}).get('homeassistant', {})}
    return reading and any(settings.get(name + '_entity_ids') for name in SETTINGS.values())
