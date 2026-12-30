"""Pause of all database writes while Home Assistant copies the files for a backup.

Home Assistant copies the SQLite files byte by byte. A transaction written during the copy would
leave old and new pages side by side in the backup. One pause covers the whole process, as a backup
does, so it also holds when the integration is reloaded meanwhile. Reading stays possible, and
control never waits: a writer skips its work instead.
"""
from contextlib import contextmanager
from functools import wraps
import logging
from threading import Condition
from time import monotonic

_LOGGER = logging.getLogger(__name__)
# Writes start again after this long, also if Home Assistant never reports the end of the backup.
MAX_PAUSE_S = 3600
# A transaction that is still running when the backup starts gets this long to finish.
DRAIN_S = 30


class StoragePaused(OSError):
    """A change that cannot be postponed was refused because a backup is running."""


class StoragePause:
    def __init__(self, clock=monotonic):
        self.clock = clock
        self._condition = Condition()
        self._writers = 0
        self._until = None

    def pause(self):
        """Refuse new writes and wait for the running ones; ``TimeoutError`` if they do not end."""
        with self._condition:
            self._until = self.clock() + MAX_PAUSE_S
            if not self._condition.wait_for(lambda: self._writers == 0, DRAIN_S):
                self._until = None
                raise TimeoutError('Database writes did not finish')
        _LOGGER.info('storage_paused: Home Assistant creates a backup')

    def resume(self):
        """Allow writes again; False if the pause had already ended."""
        with self._condition:
            active = self._active()
            self._until = None
        if active:
            _LOGGER.info('storage_resumed')
        return active

    def _active(self):
        if self._until is not None and self.clock() >= self._until:
            self._until = None
            _LOGGER.warning('storage_pause_expired: no end of the backup reported after %d minutes; writing again, '
                            'a backup that is still running may contain damaged databases', MAX_PAUSE_S // 60)
        return self._until is not None

    @contextmanager
    def writing(self):
        """Yields whether the caller may write; a backup waits until the block ends."""
        with self._condition:
            allowed = not self._active()
            self._writers += allowed
        try:
            yield allowed
        finally:
            if allowed:
                with self._condition:
                    self._writers -= 1
                    self._condition.notify_all()


STORAGE = StoragePause()


def skipped_during_backup(method):
    """The method writes to a database and may be left out while a backup runs."""
    @wraps(method)
    def write(*args, **kwargs):
        with STORAGE.writing() as allowed:
            return method(*args, **kwargs) if allowed else None
    return write


def refused_during_backup(method):
    """The method writes to a database and fails with ``StoragePaused`` while a backup runs."""
    @wraps(method)
    def write(*args, **kwargs):
        with STORAGE.writing() as allowed:
            if not allowed:
                raise StoragePaused('A backup is running')
            return method(*args, **kwargs)
    return write
