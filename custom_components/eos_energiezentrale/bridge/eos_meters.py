"""Who sends EOS the energy meters: checked regularly, shown in the settings, changed by the user.

Nothing is changed by itself: a meter next to the one of the Energiezentrale may be the same house twice or another
solar system. What the user accepts is kept in ``eos_meters.json``; everything else is read from EOS.
"""
import json
import logging
from time import monotonic

from homeassistant.helpers import issue_registry as ir

from ..const import DOMAIN
from ..energy.adapters.storage import save_json
from ..energy.control.controller import Controller
from ..energy.eos.meters import LEAVE, SETTINGS, OwnMeters, meter_keys
from ..energy.eos.setup import rejected
from ..energy.sdk.planning import external_planning

_LOGGER = logging.getLogger(__name__)

FILE = 'eos_meters.json'
ISSUE = 'eos_meters'
CHECK_INTERVAL_S = 900
RETRY_S = 120
# States that need a decision: EOS counts twice, or waits for a key that gets no values any more.
PROBLEMS = ('parallel', 'outdated')


def own_meters(coordinator, accepted=None):
    """What the Energiezentrale can send; before the first setup ends only the keys are known."""
    slices = getattr(coordinator, 'energy_slices', None)
    if slices is None:
        options = coordinator.app.config.options
        return OwnMeters(meter_keys(load_meter=options.get('load_energy_entity') or '',
                                    heat_measured=bool(options.get('heat_entity'))))
    return OwnMeters(slices.own_keys(), slices.measured(), accepted or {})


class EOSMeters:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.states = None
        self.accepted = None
        self.task = None
        self.due = float('-inf')
        self.failed = False

    @property
    def path(self):
        return self.coordinator.app.config.directory / FILE

    def own(self):
        """Executor only: with what the user accepted."""
        if self.accepted is None:
            try:
                saved = json.loads(self.path.read_text(encoding='utf-8'))
                self.accepted = {name: sorted(keys) for name, keys in saved.items() if name in SETTINGS}
            except FileNotFoundError:
                self.accepted = {}
            except (OSError, ValueError, TypeError, AttributeError):
                # The question is asked once more; nothing is lost.
                _LOGGER.warning('The accepted energy meters are damaged and are asked for again (eos_meters_rejected)')
                self.accepted = {}
        return own_meters(self.coordinator, self.accepted)

    def view(self):
        """For the panel: the energies with their state and the meters next to the own one; None before the first check."""
        if self.states is None:
            return None
        return [{'name': name, **{key: row[key] for key in ('state', 'others', 'available')}, 'problem': row['state'] in PROBLEMS}
                for name, row in self.states.items()]

    def external(self):
        return external_planning(self.coordinator.app.config.options)

    # Regular check ---------------------------------------------------------------------------
    def schedule(self):
        coordinator = self.coordinator
        if (coordinator.closing or not isinstance(coordinator.app, Controller) or self.external()
                or monotonic() < self.due or self.task and not self.task.done()):
            return
        self.due = monotonic() + CHECK_INTERVAL_S
        self.task = coordinator.hass.async_create_background_task(self.check(), 'EOS energy meters')

    def cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()

    async def check(self):
        coordinator = self.coordinator
        setup = coordinator.commissioning.setup
        try:
            states = await coordinator.hass.async_add_executor_job(lambda: setup.read_meters(self.own()))
        except Exception as error:
            # EOS may just be away, which other notices say; the last result stays.
            _LOGGER.log(logging.DEBUG if self.failed else logging.INFO,
                        'EOS energy meters not checked (eos_meters_unchecked): %s', type(error).__name__)
            self.failed, self.due = True, monotonic() + RETRY_S
            return
        self.failed = False
        if not coordinator.closing:
            self.apply(states)
            await coordinator.publish_snapshot()

    def apply(self, states):
        """Event loop: take the states and raise or clear the repair issue."""
        before = {name: row['state'] for name, row in (self.states or {}).items()}
        self.states = states
        problems = sorted(name for name, row in states.items() if row['state'] in PROBLEMS)
        if any(before.get(name) != states[name]['state'] for name in problems):
            # Only which energy it is: the names of the meters are the user's own.
            _LOGGER.warning('EOS energy meters need a decision (eos_meters_conflict): %s',
                            ', '.join(f"{name}={states[name]['state']}" for name in problems))
        if problems:
            ir.async_create_issue(self.coordinator.hass, DOMAIN, ISSUE, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                                  translation_key=ISSUE)
        else:
            ir.async_delete_issue(self.coordinator.hass, DOMAIN, ISSUE)

    # Decision of the user --------------------------------------------------------------------
    def accept(self, names):
        """Executor only: the meters EOS has for ``names`` now are right side by side."""
        own = self.own()
        states = self.coordinator.commissioning.setup.read_meters(own)
        self.accepted = {**self.accepted, **{name: sorted([states[name]['key'], *states[name]['others']]) for name in names
                                             if states[name]['key'] and states[name]['others']}}
        save_json(self.path, self.accepted)

    def change(self, choices):
        """Executor only: write the choices ({energy: SEND, KEEP or LEAVE}) and return the new states."""
        setup = self.coordinator.commissioning.setup
        choices = setup.meter_choices({'meter_sources': choices})
        if not choices:
            rejected('invalid_type', 'meter_sources')
        setup.refuse_external()
        if left := [name for name, choice in choices.items() if choice == LEAVE]:
            self.accept(left)
        return setup.change_meters(self.own(), choices)
