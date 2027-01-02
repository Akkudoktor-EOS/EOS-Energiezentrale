"""Who sends EOS the energy meters: checked regularly, shown in the settings, changed by the user.

Nothing is changed by itself: a meter next to the one of the Energiezentrale may be the same house twice or another
solar system. The meters the user accepts next to the own one are kept in ``eos_meters.json``; everything else is
read from EOS.
"""
import json
import logging
from time import monotonic

from homeassistant.helpers import entity_registry as er, issue_registry as ir

from ..const import DOMAIN
from ..energy.adapters.storage import save_json
from ..energy.control.controller import Controller
from ..energy.eos.meters import LEAVE, PREFIX, SETTINGS, OwnMeters, meter_keys
from ..energy.eos.setup import rejected
from ..energy.sdk.planning import external_planning

_LOGGER = logging.getLogger(__name__)

FILE = 'eos_meters.json'
ISSUE = 'eos_meters'
CHECK_INTERVAL_S = 900
RETRY_S = 120
# States that need a decision: EOS counts twice, or waits for a key that gets no values any more.
PROBLEMS = ('parallel', 'outdated')


def own_meters(coordinator, accepted=None, applied=None):
    """What the Energiezentrale can send; before the first setup ends only the keys are known."""
    slices = getattr(coordinator, 'energy_slices', None)
    if slices is None:
        options = coordinator.app.config.options
        return OwnMeters(meter_keys(load_meter=options.get('load_energy_entity') or '',
                                    heat_measured=bool(options.get('heat_entity'))))
    return OwnMeters(slices.own_keys(), slices.measured(), accepted or {}, applied)


class EOSMeters:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.states = None
        self.accepted = None
        self.task = None
        self.due = float('-inf')
        self.failed = False
        self.unsaved = False  # a choice EOS took but did not save, at the last check
        self.revision = 0  # Rises with every write to EOS: what a check read before it is out of date.

    @property
    def path(self):
        return self.coordinator.app.config.directory / FILE

    def own(self):
        """Executor only: with what the user accepted."""
        if self.accepted is None:
            try:
                saved = json.loads(self.path.read_text(encoding='utf-8'))
                self.accepted = {name: sorted(key for key in keys if not key.startswith(PREFIX))
                                 for name, keys in saved.items() if name in SETTINGS}
            except FileNotFoundError:
                self.accepted = {}
            except (OSError, ValueError, TypeError, AttributeError):
                # The question is asked once more; nothing is lost.
                _LOGGER.warning('The accepted energy meters are damaged and are asked for again (eos_meters_rejected)')
                self.accepted = {}
        return own_meters(self.coordinator, self.accepted, self.applied)

    def view(self):
        """For the panel: the energies with their state and the meters next to the own one; None before the first check.

        Whether the Energiezentrale measures an energy is told as of now, not as of the check."""
        if self.states is None:
            return None
        slices = getattr(self.coordinator, 'energy_slices', None)
        measured = slices.measured() if slices is not None else None
        return [{'name': name, 'state': row['state'], 'others': row['others'],
                 'available': row['key'] is not None and (measured is None or row['source'] in measured),
                 'problem': row['state'] in PROBLEMS} for name, row in self.states.items()]

    def checked(self):
        """Event loop: what the plant check looks at (``checks/meters.py``). While EOS is away the last result counts."""
        if self.external():
            return {'status': 'external'}
        rows = self.view()
        if rows is None:
            return {'status': 'unreachable'} if self.failed else None
        registry = er.async_get(self.coordinator.hass)

        def own_sensor(entity):
            entry = registry.async_get(entity)
            return entry is not None and entry.platform == DOMAIN
        return {'status': 'ready', 'rows': {row['name']: {
            **self.states[row['name']], 'available': row['available'],
            'own_sensor': bool(row['others']) and all(map(own_sensor, row['others']))} for row in rows}}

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
        """Event loop: the check ends, and with it what it found. A start finds it again."""
        if self.task and not self.task.done():
            self.task.cancel()
        self.states = None
        ir.async_delete_issue(self.coordinator.hass, DOMAIN, ISSUE)

    async def check(self):
        coordinator = self.coordinator
        setup = coordinator.commissioning.setup
        revision = self.revision

        def read():
            # A choice of the user EOS holds only in memory would be gone with its next restart. While EOS cannot
            # save it, the meters are still looked at.
            try:
                setup.save_meters()
            except Exception as error:
                _LOGGER.log(logging.DEBUG if self.unsaved else logging.INFO,
                            'EOS did not save the choice of the energy meters (eos_meters_choice_unsaved): %s', type(error).__name__)
            self.unsaved = setup.meters_unsaved
            states = setup.read_meters(self.own())
            if revision == self.revision:
                self.remember(states)
            return states
        try:
            states = await coordinator.hass.async_add_executor_job(read)
        except Exception as error:
            # EOS may just be away, which other notices say; the last result stays.
            _LOGGER.log(logging.DEBUG if self.failed else logging.INFO,
                        'EOS energy meters not checked (eos_meters_unchecked): %s', type(error).__name__)
            self.failed, self.due = True, monotonic() + RETRY_S
            if not coordinator.closing:
                await coordinator.plant_check.meters_changed()
            return
        self.failed = False
        if self.unsaved:
            self.due = monotonic() + RETRY_S
        if revision != self.revision:
            # A setup or the user changed the meters meanwhile: what was read is the past.
            self.due = float('-inf')
            return
        if not coordinator.closing:
            self.apply(states)
            await coordinator.plant_check.meters_changed()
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
    def remember(self, states, left=()):
        """Executor only: the other meters of ``left`` are right next to the own one; what EOS no longer has side by
        side is forgotten, so a meter that comes back is asked about again. Returns whether an energy was added."""
        self.own()
        side_by_side = {name: sorted(row['others']) for name, row in states.items() if row['state'] in ('parallel', 'accepted')}
        accepted = {name: keys for name, keys in self.accepted.items() if side_by_side.get(name) == keys}
        added = {name: side_by_side[name] for name in left if name in side_by_side and accepted.get(name) != side_by_side[name]}
        accepted.update(added)
        if accepted != self.accepted:
            self.accepted = accepted
            save_json(self.path, accepted)
        return bool(added)

    def applied(self, states, left):
        """Executor only: a setup wrote EOS. Its answers are remembered, and the next cycle checks anew."""
        self.due = float('-inf')
        self.revision += 1
        try:
            self.remember(states, left)
        except OSError as error:
            # EOS is set up; the question is only asked once more.
            _LOGGER.warning('The accepted energy meters were not saved (eos_meters_unsaved): %s', type(error).__name__)

    def change(self, choices):
        """Executor only: write the choices ({energy: SEND, KEEP or LEAVE}) and return the new states."""
        setup = self.coordinator.commissioning.setup
        choices = setup.meter_choices({'meter_sources': choices})
        if not choices:
            rejected('invalid_type', 'meter_sources')
        try:
            states = setup.change_meters(self.own(), choices)
        finally:
            # Also after a failure EOS may have taken the choice: the next cycle looks, and saves what is open.
            self.revision += 1
            self.due = float('-inf')
        if self.remember(states, [name for name, choice in choices.items() if choice == LEAVE]):
            states = setup.read_meters(self.own())
        return states
