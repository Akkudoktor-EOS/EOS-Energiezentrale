"""The check of the house measurements reads hourly means from the recorder statistics, else from the local history."""
from datetime import timedelta
import unittest
from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.eos_energiezentrale.bridge import measurement_check
from custom_components.eos_energiezentrale.bridge.measurement_check import Sensors, async_battery_direction, async_check

from helpers.common import temporary_project_directory
from helpers.measurement_week import FRAME, START, scaled, week

NOW = START + timedelta(days=7, minutes=20)
SENSORS = Sensors(solar='sensor.pv', grid='sensor.meter', house='sensor.house')
IDS = {'solar': 'sensor.pv', 'grid': 'sensor.meter', 'house': 'sensor.house', 'battery': 'sensor.battery'}


def statistics(hours, **omitted):
    """What the recorder returns for the hours: a row per hour and entity, as hourly means in W."""
    return {entity: [{'start': hour.start.timestamp(), 'mean': getattr(hour, key)} for hour in hours]
            for key, entity in IDS.items() if key not in omitted and getattr(hours[0], key) is not None}


def samples(hours):
    """The minute history of the same hours: the live values of the controller, import positive."""
    return [{'time': (hour.start + timedelta(minutes=minute)).isoformat(), 'solar': hour.solar, 'grid': hour.grid,
             'house_total': hour.house, 'house_total_measured': hour.house}
            for hour in hours for minute in (0, 30)]


class MeasurementCheckTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = self.enterContext(temporary_project_directory())
        self.hass = HomeAssistant(str(self.directory))
        # On the equator the sun is up from 6 to 18 o'clock UTC, as in the generated week.
        self.hass.config.latitude, self.hass.config.longitude = 0.0, 0.0
        await self.hass.config.async_set_time_zone('UTC')
        self.addAsyncCleanup(self.hass.async_stop, True)

    def recorder(self, rows):
        async def read(hass, entities, start, end):
            self.asked = (set(entities), start, end)
            return rows
        return patch.object(measurement_check, 'read_statistics', read)

    async def test_a_correct_week_from_the_statistics_has_no_finding(self):
        with self.recorder(statistics(week())):
            result = await async_check(self.hass, SENSORS, FRAME, now=NOW)
        self.assertEqual((result['status'], result['findings'], result['source'], result['reason']),
                         ('ok', [], 'recorder', None))
        self.assertEqual((result['house'], result['hours']), ('measured', 168))
        self.assertEqual(self.asked[0], {'sensor.pv', 'sensor.meter', 'sensor.house'})
        self.assertEqual((self.asked[1], self.asked[2]), (START, START + timedelta(days=7)))

    async def test_a_sensor_that_reports_kilowatts_as_watts_is_found(self):
        with self.recorder(statistics(scaled(week(), solar=1 / 1000))):
            result = await async_check(self.hass, SENSORS, FRAME, now=NOW)
        finding = result['findings'][0]
        self.assertEqual((result['status'], finding['code'], finding['suggestion']),
                         ('finding', 'unit_scale', {'kind': 'scale', 'field': 'solar', 'factor': 1000.}))

    async def test_a_grid_sensor_with_export_positive_is_read_with_its_sign_turned(self):
        rows = statistics(scaled(week(), grid=-1))
        with self.recorder(rows):
            wrong = await async_check(self.hass, SENSORS, FRAME, now=NOW)
            turned = await async_check(self.hass, SENSORS._replace(grid_factor=-1), FRAME, now=NOW)
        self.assertEqual([finding['code'] for finding in wrong['findings']], ['grid_sign'])
        self.assertEqual((turned['status'], turned['findings']), ('ok', []))

    async def test_a_battery_sensor_is_part_of_the_balance(self):
        hours = week(battery=True)
        with self.recorder(statistics(hours)):
            result = await async_check(self.hass, SENSORS._replace(battery='sensor.battery'), FRAME, now=NOW)
        self.assertEqual((result['status'], result['findings']), ('ok', []))

    async def test_a_sensor_without_statistics_is_left_out(self):
        with self.recorder(statistics(week(), house=True)):
            result = await async_check(self.hass, SENSORS, FRAME, now=NOW)
        self.assertEqual((result['status'], result['house']), ('ok', 'computed'))

    async def test_pv_that_is_not_zero_at_night_is_found_with_the_hours_of_the_sun(self):
        with self.recorder(statistics(week(pv_offset=150.))):
            result = await async_check(self.hass, SENSORS, FRAME, now=NOW)
        self.assertEqual([finding['code'] for finding in result['findings']], ['pv_at_night'])

    async def test_without_a_recorder_the_check_says_so_and_uses_the_local_history(self):
        # No recorder is loaded in this Home Assistant: its instance does not exist.
        result = await async_check(self.hass, SENSORS, FRAME, now=NOW)
        self.assertEqual((result['status'], result['reason'], result['source']), ('no_data', 'recorder_missing', None))
        hours = week()
        reads = []
        def history(start, end):
            reads.append((start, end))
            return samples(hours)
        result = await async_check(self.hass, SENSORS, FRAME, history=history, now=NOW)
        self.assertEqual((result['status'], result['source'], result['reason']), ('ok', 'history', 'recorder_missing'))
        self.assertEqual(reads, [(START, START + timedelta(days=7))])

    async def test_a_slow_database_ends_after_the_time_limit(self):
        class Slow:
            async def async_add_executor_job(self, *arguments):
                import asyncio
                await asyncio.sleep(5)
        with patch('homeassistant.components.recorder.get_instance', return_value=Slow()), \
                patch.object(measurement_check, 'CHECK_TIMEOUT_S', .05):
            result = await async_check(self.hass, SENSORS, FRAME, now=NOW)
        self.assertEqual((result['status'], result['reason']), ('no_data', 'timeout'))

    async def test_a_failing_database_is_a_reason_not_an_error(self):
        async def broken(hass, entities, start, end):
            raise OSError('disk')
        with patch.object(measurement_check, 'read_statistics', broken):
            result = await async_check(self.hass, SENSORS, FRAME, now=NOW)
        self.assertEqual((result['status'], result['reason']), ('no_data', 'recorder_failed'))

    async def test_the_sign_of_the_battery_is_read_from_the_statistics_of_the_last_days(self):
        rows = {'sensor.soc': [], 'sensor.power': []}
        for hour in range(12):
            stamp = (NOW - timedelta(hours=13 - hour)).replace(minute=0).timestamp()
            rows['sensor.soc'].append({'start': stamp, 'mean': 90 - 5 * hour})
            rows['sensor.power'].append({'start': stamp, 'mean': 500})
        with self.recorder(rows):
            self.assertEqual(await async_battery_direction(self.hass, 'sensor.soc', 'sensor.power', NOW), -1)
        self.assertEqual(self.asked[0], {'sensor.soc', 'sensor.power'})
        with self.recorder({}):
            self.assertIsNone(await async_battery_direction(self.hass, 'sensor.soc', 'sensor.power', NOW))

    async def test_without_a_working_recorder_the_sign_stays_open(self):
        self.assertIsNone(await async_battery_direction(self.hass, 'sensor.soc', 'sensor.power', NOW))
        for error in (TimeoutError(), RuntimeError('sensor.private')):
            async def broken(hass, entities, start, end):
                raise error
            with patch.object(measurement_check, 'read_statistics', broken), \
                    self.assertLogs(measurement_check.__name__, 'WARNING') as logs:
                self.assertIsNone(await async_battery_direction(self.hass, 'sensor.soc', 'sensor.power', NOW))
            self.assertNotIn('private', logs.output[0])

    async def test_without_a_sensor_nothing_is_read(self):
        with self.recorder({}):
            result = await async_check(self.hass, Sensors(), FRAME, now=NOW)
        self.assertEqual((result['status'], result['reason'], result['hours']), ('no_data', 'no_sensors', 0))
        self.assertFalse(hasattr(self, 'asked'))

    async def test_a_unreadable_history_is_ignored(self):
        def broken(start, end):
            raise OSError('disk')
        result = await async_check(self.hass, SENSORS, FRAME, history=broken, now=NOW)
        self.assertEqual((result['status'], result['reason']), ('no_data', 'recorder_missing'))

    async def test_more_sensors_than_allowed_are_not_read(self):
        sensors = Sensors(solar='sensor.a', grid='sensor.b', house='sensor.c', battery='sensor.d')
        with patch.object(measurement_check, 'MAX_SENSORS', 3), self.recorder(statistics(week())):
            result = await async_check(self.hass, sensors, FRAME, now=NOW)
        self.assertEqual(result['status'], 'no_data')
        self.assertFalse(hasattr(self, 'asked'))
