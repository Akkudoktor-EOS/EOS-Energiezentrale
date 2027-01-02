"""Vehicle goals this installation wrote to EOS, kept across reloads and restarts.

Each entry says that a goal or highest SoC of ours is in EOS and, while the configuration is kept, which
highest SoC the vehicle had before (``kept``) and which ones of ours it may have now (``written``, two while
a change is unconfirmed). It is stored before EOS gets the goal, so an answer that is lost or a restart
loses neither. All vehicles share one object; callers hold the configuration lock of the EOS.
"""
import json
import logging

from .storage import save_json

_LOGGER = logging.getLogger(__name__)
FILE = 'vehicle_goals.json'


class GoalRecords:
    """Entries by EOS address and vehicle; only in memory without a ``path``. File errors never stop a goal."""

    def __init__(self, path=None):
        self.path = path
        self.entries = None

    def _load(self):
        if self.entries is None:
            self.entries = {}
            try:
                stored = json.loads(self.path.read_text(encoding='utf-8')) if self.path is not None else {}
                self.entries = {url: {name: dict(row) for name, row in rows.items()} for url, rows in stored.items()}
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, AttributeError) as error:
                _LOGGER.warning('Vehicle goals sent to EOS could not be read: exception=%s', type(error).__name__)
        return self.entries

    def get(self, url, resource):
        """``{kept, written}`` of a goal of ours in EOS, None without one."""
        return self._load().get(url, {}).get(resource)

    def put(self, url, resource, entry):
        """Store ``entry``; None removes it. Nothing is written without a change."""
        if self.get(url, resource) == entry:
            return
        rows = self._load().setdefault(url, {})
        if entry is None:
            rows.pop(resource, None)
        else:
            rows[resource] = entry
        self._save()

    def names(self, url):
        """Vehicles with an entry in the EOS at ``url``."""
        return list(self._load().get(url, {}))

    def move(self, old, new):
        """The same EOS has another address."""
        rows = self._load().pop(old, None) if old != new else None
        if rows:
            self.entries[new] = {**self.entries.get(new, {}), **rows}
            self._save()

    def _save(self):
        if self.path is None:
            return
        try:
            save_json(self.path, self.entries)
        except OSError as error:
            _LOGGER.warning('Vehicle goals sent to EOS could not be stored: exception=%s', type(error).__name__)
