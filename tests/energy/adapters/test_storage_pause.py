"""Databases while Home Assistant copies them for a backup: no byte changes, nothing important is lost."""
from datetime import timedelta
from threading import Event, Thread
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.accounting.ledger import Accounting
from custom_components.eos_energiezentrale.energy.adapters import storage_pause
from custom_components.eos_energiezentrale.energy.adapters.history import History
from custom_components.eos_energiezentrale.energy.adapters.storage_pause import STORAGE, StoragePause, StoragePaused
from custom_components.eos_energiezentrale.energy.control.write_monitor import WriteMonitor
from helpers.accounting import sample
from helpers.common import NOW, temporary_project_directory

ZONE = ZoneInfo('Europe/Berlin')


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


@pytest.fixture(autouse=True)
def resumed():
    yield
    STORAGE.resume()


def content(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def test_no_database_changes_during_a_backup_and_the_ledger_books_the_gap_afterwards(directory):
    ledger = Accounting(directory, ZONE)
    history = History(directory / 'history.sqlite3')
    monitor = WriteMonitor(directory / 'writes.sqlite3', lambda: NOW)
    monitor.watch('wallbox', 'wallbox')
    ledger.observe(sample())
    history.write(NOW, {'pv': 1})
    monitor.record('wallbox', 'current', 6)
    monitor.flush()
    STORAGE.pause()
    before = content(directory)
    assert set(before) == {'accounting.sqlite3', 'history.sqlite3', 'writes.sqlite3'}
    for minutes in range(1, 60):
        now = NOW + timedelta(minutes=minutes)
        ledger.observe(sample(now, co2_intensity=300))
        history.write(now, {'pv': minutes})
        monitor.record('wallbox', 'current', minutes)
        monitor.flush()
    assert content(directory) == before
    # Reading goes on, with the commands counted meanwhile.
    assert history.read(NOW) == [{'pv': 1}]
    assert sum(count for count, _ in monitor.read()['hours'].values()) == 60
    assert content(directory) == before

    STORAGE.resume()
    end = NOW + timedelta(hours=1)
    ledger.observe(sample(end))
    history.write(end, {'pv': 60})
    monitor.flush()
    # 1.8 kW for the whole hour, although no reading was booked during the backup.
    report = ledger.report({'period': 'day', 'date': NOW.astimezone(ZONE).date().isoformat()}, end)
    assert report['consumers']['house']['total']['kwh'] == pytest.approx(1.8)
    assert history.read(end)[-1] == {'pv': 60}
    restarted = WriteMonitor(directory / 'writes.sqlite3', lambda: NOW)
    assert sum(count for count, _ in restarted.read()['hours'].values()) == 60


def test_new_cost_settings_are_refused_during_a_backup_and_keep_the_old_ones(directory):
    ledger = Accounting(directory, ZONE)
    STORAGE.pause()
    with pytest.raises(StoragePaused):
        ledger.configure({'capacity_wh': 5000})
    assert ledger.settings['capacity_wh'] == 11000
    STORAGE.resume()
    ledger.configure({'capacity_wh': 5000})
    assert Accounting(directory, ZONE).settings['capacity_wh'] == 5000


def test_a_ledger_is_not_opened_during_a_backup_as_that_may_convert_it(directory):
    STORAGE.pause()
    with pytest.raises(StoragePaused):
        Accounting(directory, ZONE)
    assert content(directory) == {}


def test_a_backup_waits_for_a_running_write():
    storage, writing, finish, paused = StoragePause(), Event(), Event(), Event()

    def write():
        with storage.writing():
            writing.set()
            finish.wait(5)

    def pause():
        storage.pause()
        paused.set()
    threads = [Thread(target=write), Thread(target=pause)]
    threads[0].start()
    assert writing.wait(5)
    threads[1].start()
    assert not paused.wait(.05)
    finish.set()
    assert paused.wait(5)
    for thread in threads:
        thread.join(5)
    with storage.writing() as allowed:
        assert not allowed


def test_a_write_that_does_not_end_fails_the_backup_and_later_writes_go_on(monkeypatch):
    monkeypatch.setattr(storage_pause, 'DRAIN_S', .01)
    storage = StoragePause()
    with storage.writing():
        with pytest.raises(TimeoutError):
            storage.pause()
    with storage.writing() as allowed:
        assert allowed


def test_a_failed_write_does_not_block_the_next_backup():
    storage = StoragePause()
    with pytest.raises(ValueError), storage.writing():
        raise ValueError
    storage.pause()
    assert storage.resume()


def test_writes_go_on_after_an_hour_without_the_end_of_the_backup(caplog):
    now = [0.]
    storage = StoragePause(lambda: now[0])
    storage.pause()
    now[0] = storage_pause.MAX_PAUSE_S - 1
    with storage.writing() as allowed:
        assert not allowed
    now[0] += 1
    for _ in range(2):
        with storage.writing() as allowed:
            assert allowed
    assert caplog.text.count('storage_pause_expired') == 1
    assert not storage.resume()
