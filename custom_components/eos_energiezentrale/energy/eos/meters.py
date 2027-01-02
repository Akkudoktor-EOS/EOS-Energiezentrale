"""The energy meters of EOS: the ones the Energiezentrale sends and the ones that come from elsewhere.

EOS adds up every meter of an energy (``measurement.*_emr_keys``, which its Home Assistant adapter extends by
the entities it reads). Two meters of the same house therefore count twice, two meters of two solar systems are
right; EOS cannot tell, so the user decides. Whether the Energiezentrale sends an energy is only kept in EOS:
EOS takes a value exactly when its key is in the list.
"""
from collections.abc import Callable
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
# The forecasts that can learn from a meter: the load with another provider of EOS, the PV one with a switch.
PLAIN_LOAD, ADJUSTED_LOAD = 'LoadAkkudoktor', 'LoadAkkudoktorAdjusted'
CALIBRATED_PV = 'PVForecastAkkudoktor'


@dataclass(frozen=True)
class OwnMeters:
    """What the Energiezentrale can send: the key of each energy and those it measures (None: not known yet)."""
    keys: dict = field(default_factory=dict)
    measured: frozenset | None = None
    # {energy: other meters} the user accepted next to the own one.
    accepted: dict = field(default_factory=dict)
    # Told what a setup wrote: (the new ``meter_states``, the energies the user left side by side).
    applied: Callable | None = field(default=None, compare=False)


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


def learning(configuration):
    """{energy: whether the forecast of EOS learns from its meter}; None where it cannot, whatever is set."""
    load, pv = configuration.get('load') or {}, configuration.get('pvforecast') or {}
    provider, offered = load.get('provider'), load.get('providers')
    adjustable = not isinstance(offered, list) or ADJUSTED_LOAD in offered
    calibrated = (pv.get('akkudoktor') or {}).get('calibration_enabled') if pv.get('provider') == CALIBRATED_PV else None
    return {'load': True if provider == ADJUSTED_LOAD else False if provider == PLAIN_LOAD and adjustable else None,
            'solar': calibrated if isinstance(calibrated, bool) else None}


def meter_states(configuration, own=None):
    """{energy: {'state', 'others', 'key', 'source', 'available', 'learns', 'former'}} of the configuration of EOS.

    'missing': EOS has no meter. 'own': only the Energiezentrale sends it. 'outdated': EOS still has a former key of
    the Energiezentrale. 'other': it comes from elsewhere. 'parallel': both, EOS adds them up. 'accepted': both, and
    the user said that this is right. ``source`` is the total the key counts, ``available`` whether the
    Energiezentrale measures it, ``learns`` whether the forecast of EOS uses it (``learning``), ``former``
    that of the Energiezentrale EOS has only a former key, which gets no values."""
    own = own or OwnMeters()
    measured, (adapter, reading) = configuration.get('measurement') or {}, _adapter(configuration)
    result, learns = {}, learning(configuration)
    for name, setting in SETTINGS.items():
        source = 'house' if name == 'load' and heat_planned(configuration) else name
        entities = _names(adapter.get(setting + '_entity_ids'))
        # EOS enters what its adapter reads in the keys itself. With the adapter off nothing fills these any more:
        # they are no meter, and sending the value takes their place.
        listed = list(dict.fromkeys([*(key for key in _names(measured.get(setting + '_keys')) if reading or key not in entities),
                                     *(entities if reading else ())]))
        ours, others = [key for key in listed if key.startswith(PREFIX)], [key for key in listed if not key.startswith(PREFIX)]
        key = own.keys.get(source)
        if ours and others:
            # A former own key gets no values any more: that needs a decision again.
            state = 'accepted' if ours == [key] and own.accepted.get(name) == sorted(others) else 'parallel'
        elif others:
            state = 'other'
        elif ours:
            state = 'own' if ours == [key] else 'outdated'
        else:
            state = 'missing'
        result[name] = {'state': state, 'others': others, 'key': key, 'source': source,
                        'available': key is not None and (own.measured is None or source in own.measured),
                        'learns': learns.get(name), 'former': bool(ours) and key not in ours}
    return result


def default_choice(row):
    """What the setup does without an answer: it takes an empty place and renews its own key, but removes no meter."""
    return SEND if row['state'] in ('missing', 'own', 'outdated') else LEAVE


def unsendable(states, choices):
    """The energies of ``choices`` that would replace a meter by a value the Energiezentrale does not measure."""
    return [name for name, choice in choices.items()
            if choice == SEND and states[name]['others'] and not states[name]['available']]


def meter_patch(configuration, own, choices):
    """The changes of the EOS configuration for ``choices`` ({energy: SEND, KEEP or LEAVE}), {} without any."""
    states = meter_states(configuration, own)
    measured, (adapter, reading) = configuration.get('measurement') or {}, _adapter(configuration)
    keys, entities = {}, {}
    for name, choice in choices.items():
        row, setting = states[name], SETTINGS[name]
        listed = _names(measured.get(setting + '_keys'))
        others = [key for key in listed if not key.startswith(PREFIX)]
        if choice == SEND:
            # Without its key (the heat pump EOS plans is not measured) the Energiezentrale only takes back its own.
            wanted = [row['key']] if row['key'] else others
            if row['key'] and reading and _names(adapter.get(setting + '_entity_ids')):
                # Otherwise the adapter of EOS would enter them again. One that is off enters nothing.
                entities[setting + '_entity_ids'] = []
        elif choice == KEEP and row['others']:
            wanted = others
        elif choice == LEAVE and row['others'] and listed != others and [
                key for key in listed if key.startswith(PREFIX)] != [row['key']]:
            # Side by side stays, with the key the Energiezentrale sends now instead of a former one. Without one
            # (the heat pump EOS plans is not measured) the former key only goes: nothing fills it any more.
            wanted = [*([row['key']] if row['key'] else []), *others]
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
