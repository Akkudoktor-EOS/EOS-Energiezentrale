"""Real OCPP frames: authentication, setup, measurements and acknowledged limits."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from ocpp.routing import on
from ocpp.v16 import ChargePoint, call, call_result
from ocpp.v16.enums import Action
import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport import ocpp_server as _ocpp_server
from custom_components.eos_energiezentrale.energy.plugins._transport.ocpp_server import (
    Socket, WIRE_LOG, OCPPError, power_watts,
)
from custom_components.eos_energiezentrale.energy.sdk.contracts import UnsupportedFeature
from custom_components.eos_energiezentrale.energy.control.drivers import WALLBOX_DRIVERS
from custom_components.eos_energiezentrale.energy.sdk.failures import PluginParameterError


PASSWORD = 'test-only-ocpp-password'
CONTROL = ('profile', 'start', 'stop')


class Charger(ChargePoint):
    def __init__(self, websocket, configuration=None):
        super().__init__('simulator', Socket(websocket), response_timeout=3, logger=WIRE_LOG)
        self.commands = []
        self.tasks = []
        self.transaction = None
        self.profile_status = self.start_status = 'Accepted'
        self.confirm_start = True
        self.configuration = configuration if configuration is not None else {
            'SupportedFeatureProfiles':'Core,SmartCharging,RemoteTrigger',
            'MeterValuesSampledData':'Power.Active.Import', 'MeterValueSampleInterval':'10'}

    def control(self):
        return [command for command in self.commands if command[0] in CONTROL]

    def limits(self):
        return [command[2]['charging_schedule']['charging_schedule_period'] for command in self.commands if command[0] == 'profile']

    @on(Action.get_configuration)
    async def get_configuration(self, key=None):
        self.commands.append(('get_configuration', key))
        return call_result.GetConfiguration(configuration_key=[
            {'key':name, 'readonly':False, 'value':value} for name, value in self.configuration.items()])

    @on(Action.change_configuration)
    async def change_configuration(self, key, value):
        self.commands.append(('change_configuration', key, value))
        return call_result.ChangeConfiguration(status='Accepted')

    @on(Action.trigger_message)
    async def trigger_message(self, requested_message, connector_id=None):
        self.commands.append(('trigger', requested_message))
        return call_result.TriggerMessage(status='Accepted')

    @on(Action.set_charging_profile)
    async def profile(self, connector_id, cs_charging_profiles):
        self.commands.append(('profile', connector_id, cs_charging_profiles))
        return call_result.SetChargingProfile(status=self.profile_status)

    @on(Action.remote_start_transaction)
    async def remote_start(self, id_tag, connector_id=None, **kwargs):
        self.commands.append(('start', connector_id))
        if self.start_status == 'Accepted' and self.confirm_start:
            self.tasks.append(asyncio.create_task(self.started(id_tag)))
        return call_result.RemoteStartTransaction(status=self.start_status)

    @on(Action.remote_stop_transaction)
    async def remote_stop(self, transaction_id):
        self.commands.append(('stop', transaction_id))
        return call_result.RemoteStopTransaction(status='Accepted')

    async def started(self, id_tag):
        result = await self.call(call.StartTransaction(connector_id=1, id_tag=id_tag,
            meter_start=0, timestamp=datetime.now(timezone.utc).isoformat()))
        assert result.id_tag_info['status'] == 'Accepted'
        self.transaction = result.transaction_id
        await self.status('Charging')

    async def status(self, value, connector=1, error='NoError'):
        await self.call(call.StatusNotification(connector_id=connector, error_code=error, status=value))

    async def meter(self, watts, *, stamp=None, connector=1, context=None, **kwargs):
        sample = {'measurand':'Power.Active.Import','value':str(watts),'unit':'W'}
        if context:
            sample['context'] = context
        block = {'timestamp':(stamp or datetime.now(timezone.utc)).isoformat(), 'sampledValue':[sample]}
        await self.call(call.MeterValues(connector_id=connector, meter_value=[block], **kwargs))


def unused_port():
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1',0))
        return reservation.getsockname()[1]


async def until(condition, timeout=10):
    # Upper bound only: returns as soon as the condition holds, so a loaded parallel run never fails by chance.
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError('condition not reached')
        await asyncio.sleep(.02)


@asynccontextmanager
async def station(client_ssl=True, configuration=None, boot=True, **params):
    port = unused_port()
    with patch.dict('os.environ', {'EOS_OCPP_PASSWORD':PASSWORD}):
        box = WALLBOX_DRIVERS['ocpp'](None, {'port':port, **params})
        try:
            await asyncio.to_thread(box.read, {}, datetime.now(timezone.utc))
            async with aiohttp.ClientSession() as http:
                scheme='https' if params.get('tls_cert') else 'http'
                async with http.ws_connect(f'{scheme}://127.0.0.1:{port}/wallbox', ssl=client_ssl,
                        protocols=('ocpp1.6',), headers={'Authorization':aiohttp.encode_basic_auth('wallbox',PASSWORD)}) as ws:
                    cp = Charger(ws, configuration)
                    reader = asyncio.create_task(cp.start())
                    try:
                        if boot:
                            result = await cp.call(call.BootNotification(charge_point_vendor='Simulator',charge_point_model='Test'))
                            assert result.status == 'Accepted'
                            await until(lambda: box.server.setup_state != 'pending')
                        await cp.status('Preparing')
                        await cp.meter(0)
                        yield box, cp, http, port
                        if cp.tasks:
                            await asyncio.gather(*cp.tasks)
                    finally:
                        for task in cp.tasks:
                            if not task.done():
                                task.cancel()
                        reader.cancel()
                        await asyncio.gather(reader,*cp.tasks,return_exceptions=True)
        finally:
            await asyncio.to_thread(box.close)


def read(box):
    return box.read({},datetime.now(timezone.utc))


def test_charging_starts_a_waiting_vehicle_and_pausing_keeps_its_transaction_open():
    async def scenario():
        async with station() as (box, cp, _, _):
            state = await asyncio.to_thread(read,box)
            assert state.status == 'connected' and state.phases == 3
            assert state.watts == 0 and not state.enabled and state.amps == 0
            await asyncio.to_thread(box.charge, 10, state)
            await asyncio.gather(*cp.tasks)
            assert cp.transaction is not None
            assert [command[0] for command in cp.control()] == ['profile','start']
            profile = cp.control()[0][2]
            assert profile['charging_profile_purpose'] == 'TxDefaultProfile' and profile['stack_level'] == 1
            assert profile['charging_schedule']['charging_rate_unit'] == 'A'
            # The schedule starts a minute early, so a charger clock running behind still applies it.
            start = datetime.fromisoformat(profile['charging_schedule']['start_schedule'])
            assert 55 <= (datetime.now(timezone.utc) - start).total_seconds() <= 65
            assert cp.limits()[0] == [{'start_period':0,'limit':10.,'number_phases':3},
                                      {'start_period':240,'limit':0.,'number_phases':3}]
            await cp.meter(6900)
            state = await asyncio.to_thread(read,box)
            assert state.enabled and state.watts == 6900 and state.amps == 10 and state.status == 'charging'
            # Pause: 0 A, no RemoteStopTransaction; the vehicle keeps its session.
            await asyncio.to_thread(box.pause,state)
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':3}]
            assert 'stop' not in [command[0] for command in cp.commands]
            await cp.status('SuspendedEVSE')
            await cp.meter(0)
            state = await asyncio.to_thread(read,box)
            assert not state.enabled and state.amps == 0 and box.server.transaction == cp.transaction
            # Resume: only a new limit, no second start.
            await asyncio.to_thread(box.charge,8,state)
            assert [command[0] for command in cp.control()] == ['profile','start','profile','profile']
            assert cp.limits()[-1][0]['limit'] == 8.
            assert (await asyncio.to_thread(read,box)).enabled
            with pytest.raises(UnsupportedFeature):
                box.phase(1,state)
    asyncio.run(scenario())


def test_an_unchanged_limit_is_renewed_only_with_a_fresh_valid_reading():
    async def scenario():
        async with station() as (box, cp, _, _):
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            await cp.meter(6900)
            state = await asyncio.to_thread(read,box)
            count = len(cp.limits())
            await asyncio.to_thread(box.hold,10,state)
            assert len(cp.limits()) == count
            box.profile_at -= 31
            await asyncio.to_thread(box.hold,10,state)
            assert len(cp.limits()) == count + 1 and cp.limits()[-1][0]['limit'] == 10.
            box.profile_at -= 31
            stale = SimpleNamespace(**{**state.__dict__, 'sample':datetime.now(timezone.utc)-timedelta(seconds=121)})
            await asyncio.to_thread(box._hold,10,stale)
            assert len(cp.limits()) == count + 1
    asyncio.run(scenario())


def test_rejected_profile_never_starts_a_transaction_and_logs_without_private_frames(caplog):
    async def scenario():
        async with station() as (box,cp,_,_):
            cp.profile_status='Rejected'
            with pytest.raises(OCPPError):
                await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            assert [entry[0] for entry in cp.control()]==['profile']
            assert cp.transaction is None
            assert any(row['code']=='plugin_operation_failed' for row in box.telemetry_status)
    asyncio.run(scenario())
    assert 'set_charging_profile' in caplog.text
    assert PASSWORD not in caplog.text and 'sampledValue' not in caplog.text


def test_accepting_remote_start_without_transaction_is_not_a_confirmed_start(monkeypatch):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    async def scenario():
        async with station() as (box,cp,_,_):
            cp.confirm_start=False
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            assert not (await asyncio.to_thread(read,box)).enabled
            monkeypatch.setattr(plugin,'START_CONFIRM_S',0)
            with pytest.raises(OCPPError,match='start was not confirmed') as failure:
                await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            assert failure.value.reason=='ocpp_start_unconfirmed'
            assert cp.limits()[-1][0]['limit']==0
            # The next attempt is a new start.
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            assert [command[0] for command in cp.control()]==['profile','start','profile','profile','start']
    asyncio.run(scenario())


def test_a_charger_that_starts_in_its_next_cycle_gets_one_start_and_keeps_its_limit():
    # openWB handles a remote start in its own control cycle of 10 s.
    async def scenario():
        async with station() as (box,cp,_,_):
            cp.confirm_start=False
            for _ in range(3):
                await asyncio.to_thread(box.charge,16,await asyncio.to_thread(read,box))
            assert [command[0] for command in cp.control()]==['profile','start']
            await cp.started('EOS')
            state=await asyncio.to_thread(read,box)
            assert state.enabled and state.amps==16
            assert all(period[0]['limit']==16 for period in cp.limits())
            assert not [row for row in box.telemetry_status if row['code']=='plugin_operation_failed']
    asyncio.run(scenario())


def test_a_pause_while_the_start_is_open_keeps_a_late_start_at_zero(monkeypatch):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    async def scenario():
        async with station() as (box,cp,_,_):
            cp.confirm_start=False
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await asyncio.to_thread(box.pause,await asyncio.to_thread(read,box))
            assert cp.limits()[-1][0]['limit']==0
            # Long after the pause a new charge is a new start, not a failed old one.
            monkeypatch.setattr(plugin,'START_CONFIRM_S',0)
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            assert [command[0] for command in cp.control()][-2:]==['profile','start']
    asyncio.run(scenario())


@pytest.mark.parametrize('ended',['Finishing','Preparing','Available'])
def test_a_session_that_ended_between_two_cycles_is_no_failed_start(monkeypatch,ended):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    async def scenario():
        async with station() as (box,cp,_,_):
            await asyncio.to_thread(box.charge,16,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            # An unchanged current is only held, so no further charge sees the running session.
            await cp.call(call.StopTransaction(transaction_id=cp.transaction,meter_stop=1,
                timestamp=datetime.now(timezone.utc).isoformat()))
            await cp.status(ended)
            if ended=='Available':
                await cp.status('Preparing')
            monkeypatch.setattr(plugin,'START_CONFIRM_S',0)
            await asyncio.to_thread(box.charge,16,await asyncio.to_thread(read,box))
            assert all(period[0]['limit']==16 for period in cp.limits())
            starts=[command[0] for command in cp.control()].count('start')
            assert starts==(1 if ended=='Finishing' else 2)
    asyncio.run(scenario())


async def waiting(box,cp):
    """A vehicle without charge demand, paused by control."""
    state=await asyncio.to_thread(read,box)
    await asyncio.to_thread(box.pause,state)
    await asyncio.to_thread(box.prepare,state)
    return state


def test_a_waiting_vehicle_gets_its_session_at_zero_and_charges_later_without_a_start():
    async def scenario():
        async with station() as (box,cp,_,_):
            await waiting(box,cp)
            await asyncio.gather(*cp.tasks)
            await cp.status('SuspendedEVSE')
            with box.server.changed:
                box.server.watts=box.server.watts_at=None  # No readings before any current flows.
            for _ in range(3):
                state=await asyncio.to_thread(read,box)
                assert state.watts==0 and not state.enabled and not box.stop_due(state)
                await asyncio.to_thread(box.prepare,state)
            assert [command[0] for command in cp.control()]==['profile','start']
            assert cp.limits()[-1][0]['limit']==0
            await asyncio.to_thread(box.charge,10,state)
            assert [command[0] for command in cp.control()]==['profile','start','profile']
            state=await asyncio.to_thread(read,box)
            assert state.enabled and state.amps==10 and state.watts==0
    asyncio.run(scenario())


def test_a_refused_early_start_is_no_error_and_the_charge_starts_later():
    async def scenario():
        async with station() as (box,cp,_,_):
            cp.start_status='Rejected'
            for _ in range(3):
                await waiting(box,cp)
            assert [command[0] for command in cp.control()].count('start')==1
            assert not [row for row in box.telemetry_status if row['code']=='plugin_operation_failed']
            cp.start_status='Accepted'
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            assert (await asyncio.to_thread(read,box)).enabled
    asyncio.run(scenario())


def test_no_early_start_after_a_session_ended_until_the_vehicle_is_plugged_in_again():
    async def scenario():
        async with station() as (box,cp,_,_):
            await waiting(box,cp)
            await asyncio.gather(*cp.tasks)
            await cp.call(call.StopTransaction(transaction_id=cp.transaction,meter_stop=1,
                timestamp=datetime.now(timezone.utc).isoformat()))
            await cp.status('Preparing')
            await waiting(box,cp)
            assert [command[0] for command in cp.control()].count('start')==1
            await cp.status('Finishing')
            await asyncio.to_thread(read,box)
            assert box.idle_reason()=='replug_needed'
            await cp.status('Available')
            await cp.status('Preparing')
            await waiting(box,cp)
            assert [command[0] for command in cp.control()].count('start')==2
    asyncio.run(scenario())


def test_a_running_session_is_taken_over_at_its_measured_current():
    async def scenario():
        async with station() as (box,cp,_,_):
            await cp.call(call.StartTransaction(connector_id=1,id_tag='own-card',meter_start=0,
                timestamp=datetime.now(timezone.utc).isoformat()))
            await cp.status('Charging')
            await cp.meter(6900)
            state=await asyncio.to_thread(read,box)
            assert state.enabled and state.amps==10
            with box.server.changed:
                box.server.watts_at-=121
            assert (await asyncio.to_thread(read,box)).amps is None  # Old readings are no basis.
    asyncio.run(scenario())


def test_a_waiting_session_without_readings_charges_after_a_reconnect(monkeypatch):
    async def scenario():
        async with station() as (box,cp,_,_):
            await waiting(box,cp)
            await asyncio.gather(*cp.tasks)
            with box.server.changed:  # As after a reconnect or a restart: nothing is known.
                box.server.watts=box.server.watts_at=box.server.limit=None
                box.server.prepared=False
            await cp.status('SuspendedEVSE')
            state=await asyncio.to_thread(read,box)
            assert state.watts is None
            await asyncio.to_thread(box.pause,state)
            state=await asyncio.to_thread(read,box)
            assert state.watts==0
            await asyncio.to_thread(box.charge,10,state)
            assert cp.limits()[-1][0]['limit']==10
            # While current may flow, a missing reading stays unknown.
            with box.server.changed:
                box.server.watts_at-=121
            assert (await asyncio.to_thread(read,box)).watts is None
    asyncio.run(scenario())


def test_the_early_start_first_secures_zero_current():
    async def scenario():
        async with station() as (box,cp,_,_):
            await asyncio.to_thread(box.prepare,await asyncio.to_thread(read,box))
            assert [command[0] for command in cp.control()]==['profile','start']
            assert cp.limits()[0][0]['limit']==0
            await asyncio.gather(*cp.tasks)
            # The charger gives up the waiting session: only plugging in again helps.
            await cp.call(call.StopTransaction(transaction_id=cp.transaction,meter_stop=0,
                timestamp=datetime.now(timezone.utc).isoformat()))
            await cp.status('Finishing')
            await asyncio.to_thread(read,box)
            assert box.idle_reason()=='replug_needed'
    asyncio.run(scenario())


def test_a_finished_vehicle_found_at_the_start_is_not_told_to_plug_in_again():
    async def scenario():
        async with station() as (box,cp,_,_):
            with box.server.changed:
                box.server.had_session=None
            await cp.status('Finishing')
            await asyncio.to_thread(read,box)
            assert box.idle_reason()=='vehicle_complete'
    asyncio.run(scenario())


def test_a_session_that_stays_preparing_without_readings_can_still_charge():
    async def scenario():
        async with station() as (box,cp,_,_):
            await waiting(box,cp)
            await asyncio.gather(*cp.tasks)
            await cp.status('Preparing')
            with box.server.changed:
                box.server.watts_at-=121
            state=await asyncio.to_thread(read,box)
            assert box.server.transaction and state.watts==0
            await asyncio.to_thread(box.charge,10,state)
            assert cp.limits()[-1][0]['limit']==10
    asyncio.run(scenario())


@pytest.mark.parametrize('early',[False,True])
def test_a_charge_released_before_the_transaction_arrives_has_a_known_power(early):
    async def scenario():
        async with station() as (box,cp,_,_):
            cp.confirm_start=False
            with box.server.changed:
                box.server.watts_at-=121
            if early:
                await waiting(box,cp)
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await cp.started('EOS')
            state=await asyncio.to_thread(read,box)
            assert state.enabled and state.watts==0
    asyncio.run(scenario())


def test_a_lost_connection_ends_the_open_start_but_keeps_the_session_at_zero():
    async def scenario():
        async with station() as (box,cp,_,_):
            cp.confirm_start=False
            await waiting(box,cp)
            await cp._connection.websocket.close()
            await until(lambda: box.server.session is None)
            assert box.server.start_at is None and not box.server.prepare_tried and box.server.prepared
    asyncio.run(scenario())


def test_a_refused_stop_after_a_timeout_is_an_answer():
    async def scenario():
        async with station() as (box,cp,_,_):
            state=await asyncio.to_thread(read,box)
            with box.server.changed:
                box.server.unanswered=True
            cp.profile_status='Rejected'
            with pytest.raises(OCPPError):
                await asyncio.to_thread(box.pause,state)
            assert not box.stops_by_itself()
    asyncio.run(scenario())


async def authorized(cp,tag):
    return (await cp.call(call.Authorize(id_tag=tag))).id_tag_info['status']


def test_only_the_tag_of_a_running_session_is_accepted_meanwhile():
    async def scenario():
        async with station() as (box,cp,_,_):
            assert await authorized(cp,'any-card')=='Accepted'
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            assert await authorized(cp,'any-card')=='Invalid'
            assert await authorized(cp,'eos')=='Accepted'
            # The tag may belong to a vehicle at the other connector.
            await cp.status('Preparing',connector=2)
            assert await authorized(cp,'any-card')=='Accepted'
    asyncio.run(scenario())


def test_with_a_list_only_permitted_tags_and_the_own_one_are_accepted():
    async def scenario():
        async with station(allowed_tags='04AB, guest ') as (box,cp,_,_):
            assert [await authorized(cp,tag) for tag in ('04ab','Guest','EOS','other')]==[
                'Accepted','Accepted','Accepted','Invalid']
            result=await cp.call(call.StartTransaction(connector_id=1,id_tag='other',meter_start=0,
                timestamp=datetime.now(timezone.utc).isoformat()))
            assert result.id_tag_info['status']=='Invalid'
    asyncio.run(scenario())


def test_only_an_unreachable_charger_stops_by_itself():
    async def scenario():
        async with station() as (box,cp,_,_):
            await asyncio.to_thread(read,box)
            assert not box.stops_by_itself()
            with box.server.changed:
                box.server.last_seen-=181
            assert box.stops_by_itself()
            with box.server.changed:
                box.server.seen()
                box.server.unanswered=True  # A lost connection is noticed late.
            assert box.stops_by_itself()
            await cp.status('Preparing')
            assert not box.stops_by_itself()
    asyncio.run(scenario())


def test_a_session_started_by_the_charger_itself_is_accepted_and_regulated():
    async def scenario():
        async with station() as (box,cp,_,_):
            result=await cp.call(call.Authorize(id_tag='own-card'))
            assert result.id_tag_info['status']=='Accepted'
            result=await cp.call(call.StartTransaction(connector_id=1,id_tag='own-card',meter_start=0,
                timestamp=datetime.now(timezone.utc).isoformat()))
            assert result.id_tag_info['status']=='Accepted'
            assert box.server.transaction==result.transaction_id
            await cp.status('Charging')
            await cp.meter(4000)
            await asyncio.to_thread(box.charge,7,await asyncio.to_thread(read,box))
            assert [command[0] for command in cp.control()]==['profile']
    asyncio.run(scenario())


def test_unplugging_and_a_reboot_forget_the_remembered_transaction():
    async def scenario():
        async with station() as (box,cp,_,_):
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            assert box.server.transaction is not None
            # A reboot does not end the session yet; the first conclusive status decides.
            await cp.call(call.BootNotification(charge_point_vendor='Simulator',charge_point_model='Test'))
            assert box.server.transaction is not None
            await cp.status('Preparing')
            assert box.server.transaction is None
            state=await asyncio.to_thread(read,box)
            assert not state.enabled
            await asyncio.to_thread(box.charge,10,state)
            await asyncio.gather(*cp.tasks)
            assert [command[0] for command in cp.control()].count('start')==2
            # Unplugged without a StopTransaction: the session is over.
            await cp.status('Available')
            state=await asyncio.to_thread(read,box)
            assert box.server.transaction is None and state.status=='disconnected' and state.watts==0
    asyncio.run(scenario())


def test_a_reboot_into_a_running_session_keeps_it():
    async def scenario():
        async with station() as (box,cp,_,_):
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            transaction=box.server.transaction
            await cp.call(call.BootNotification(charge_point_vendor='Simulator',charge_point_model='Test'))
            await cp.status('Charging')
            assert box.server.transaction==transaction and not box.server.rebooted
    asyncio.run(scenario())


def test_freshness_follows_receipt_time_not_the_charger_clock():
    async def scenario():
        async with station() as (box,cp,_,_):
            ahead=datetime.now(timezone.utc)+timedelta(hours=1)
            await cp.meter(2500, stamp=ahead)
            assert (await asyncio.to_thread(read,box)).watts==2500
            # Older than the last charger time, another connector or a boundary snapshot: ignored.
            await cp.meter(9999, stamp=ahead-timedelta(seconds=1))
            await cp.meter(9999, connector=2)
            await cp.meter(9999, stamp=ahead+timedelta(seconds=1), context='Transaction.End')
            state=await asyncio.to_thread(read,box)
            assert state.watts==2500
            assert 0 <= (datetime.now(timezone.utc)-state.sample).total_seconds() < 5
    asyncio.run(scenario())


def test_a_charger_clock_set_back_does_not_freeze_the_power(monkeypatch):
    async def scenario():
        async with station() as (box,cp,_,_):
            now=datetime.now(timezone.utc)
            await cp.meter(11000, stamp=now+timedelta(hours=1))
            await cp.meter(0, stamp=now)
            assert (await asyncio.to_thread(read,box)).watts==11000
            # Nothing newer arrives: from now on the corrected clock counts.
            monkeypatch.setattr(_ocpp_server,'REBASE_S',0)
            await cp.meter(0, stamp=now+timedelta(seconds=10))
            monkeypatch.undo()
            assert (await asyncio.to_thread(read,box)).watts==0
            await cp.meter(2500, stamp=now+timedelta(seconds=20))
            await cp.meter(9999, stamp=now+timedelta(seconds=15))
            assert (await asyncio.to_thread(read,box)).watts==2500
    asyncio.run(scenario())


def test_stale_power_during_a_session_is_invalid_but_an_idle_connector_draws_nothing():
    async def scenario():
        async with station() as (box,cp,_,_):
            with box.server.changed:
                box.server.watts_at-=121
            # Idle without transaction: a known zero, not missing data.
            assert (await asyncio.to_thread(read,box)).watts==0
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            await cp.meter(6900)
            with box.server.changed:
                box.server.watts_at-=121
            state=await asyncio.to_thread(read,box)
            assert state.watts is None
            # Missing power while charging becomes a notice only once it lasts.
            assert state.status=='charging' and not box.telemetry_status
            box._read_grace.since={key:value-timedelta(seconds=31) for key,value in box._read_grace.since.items()}
            await asyncio.to_thread(read,box)
            assert any(row['code']=='plugin_measurements_incomplete' for row in box.telemetry_status)
            await cp.status('Faulted',connector=0,error='OtherError')
            assert (await asyncio.to_thread(read,box)).status=='error'
    asyncio.run(scenario())


def test_setup_reads_capabilities_and_configures_missing_meter_values():
    configuration={'SupportedFeatureProfiles':'Core,SmartCharging','ChargeProfileMaxStackLevel':'3',
        'ChargingScheduleAllowedChargingRateUnit':'Power','MeterValuesSampledData':'Energy.Active.Import.Register',
        'MeterValueSampleInterval':'60'}
    async def scenario():
        async with station(configuration=configuration) as (box,cp,_,_):
            assert ('change_configuration','MeterValuesSampledData','Power.Active.Import,Current.Offered') in cp.commands
            assert ('change_configuration','MeterValueSampleInterval','10') in cp.commands
            # Without RemoteTrigger in the feature list, nothing is triggered.
            assert not [command for command in cp.commands if command[0]=='trigger']
            server=box.server
            assert (server.stack_level,server.rate_unit,server.remote_trigger,server.smart_charging)==(3,'W',False,True)
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            profile=cp.control()[0][2]
            assert profile['stack_level']==3 and profile['charging_schedule']['charging_rate_unit']=='W'
            assert cp.limits()[0][0]['limit']==6900.
            diagnostics=box.read_diagnostics
            assert diagnostics['setup']=='configured' and diagnostics['vendor']=='Simulator'
    asyncio.run(scenario())


def test_setup_leaves_existing_meter_values_and_can_be_disabled():
    async def scenario():
        async with station() as (_,cp,_,_):
            # Both triggers are sent asynchronously after the setup; wait for them before judging the setup.
            await until(lambda: ('trigger','MeterValues') in cp.commands
                        and ('trigger','StatusNotification') in cp.commands)
            assert not [command for command in cp.commands if command[0]=='change_configuration']
        async with station(configuration={'MeterValuesSampledData':''},configure_meter_values=False) as (_,cp,_,_):
            assert not [command for command in cp.commands if command[0]=='change_configuration']
    asyncio.run(scenario())


def test_a_charger_without_boot_notification_is_configured_after_connecting():
    async def scenario():
        with patch.object(_ocpp_server,'BOOT_WAIT_S',.05):
            async with station(boot=False) as (box,cp,_,_):
                await until(lambda: box.server.setup_state!='pending')
                assert cp.commands[0][0]=='get_configuration'
    asyncio.run(scenario())


def test_missing_meter_values_are_requested():
    async def scenario():
        async with station() as (box,cp,_,_):
            count=cp.commands.count(('trigger','MeterValues'))
            with box.server.changed:
                box.server.watts_at-=31
                box.server.last_trigger-=31
            await until(lambda: cp.commands.count(('trigger','MeterValues'))>count)
            assert cp.commands.count(('trigger','MeterValues'))==count+1  # one request, no burst
    asyncio.run(scenario())


def test_wrong_credentials_identity_protocol_and_duplicate_connection_are_rejected(caplog):
    async def scenario():
        async with station() as (box,cp,http,port):
            cases=[('wallbox', 'wallbox', 'wrong', ('ocpp1.6',),401),
                   ('other', 'wallbox', PASSWORD, ('ocpp1.6',),401),
                   ('wallbox', 'wallbox', PASSWORD, ('ocpp2.0.1',),400),
                   ('wallbox', 'wallbox', PASSWORD, ('ocpp1.6',),409)]
            for identity,user,password,protocols,status in cases:
                with pytest.raises(aiohttp.WSServerHandshakeError) as failure:
                    await http.ws_connect(f'http://127.0.0.1:{port}/{identity}',protocols=protocols,
                                          headers={'Authorization':aiohttp.encode_basic_auth(user,password)})
                assert failure.value.status==status
                await asyncio.to_thread(read,box)
            assert box.server.session is not None
            assert cp.transaction is None
    asyncio.run(scenario())
    assert 'authentication_failed' in caplog.text and 'protocol_unsupported' in caplog.text
    assert PASSWORD not in caplog.text


def test_phase_power_is_summed_only_when_complete_and_not_double_counted():
    values=[{'measurand':'Power.Active.Import','phase':phase,'value':'1.1','unit':'kW'} for phase in ('L1','L2','L3')]
    assert power_watts(values,3)==3300
    assert power_watts(values[:2],3) is None
    assert power_watts(values+[{'measurand':'Power.Active.Import','value':'5000'}],3)==5000
    assert power_watts([{'value':'1000','measurand':'Energy.Active.Import.Register'}],3) is None
    assert power_watts([{'value':'nan','measurand':'Power.Active.Import'}],3) is None


@pytest.mark.parametrize('params',[
    {'port':0}, {'port':9000.5}, {'connector':0}, {'max_current':81},
    {'bind_address':'not-an-IP'}, {'charge_point_id':'bad/path'}, {'id_tag':'x'*21},
    {'password_env':'INVALID-VAR'}, {'tls_cert':'cert.pem'}, {'password':'short'},
    {'configure_meter_values':'yes'}, {'phase_switching':True,'phases':'1'}, {'phase_switching':'yes'},
])
def test_invalid_configuration_does_not_open_listener(params):
    with pytest.raises(PluginParameterError):
        WALLBOX_DRIVERS['ocpp'](None,params)


def test_configuration_is_lazy_and_missing_password_is_visible_without_binding():
    with patch.dict('os.environ',{},clear=True):
        box=WALLBOX_DRIVERS['ocpp'](None,{})
        assert box.server is None
        with pytest.raises(OCPPError,match='password is unavailable'):
            read(box)
        assert box.server.thread is None
        box.close()


def test_listener_port_is_released_on_close_and_close_is_idempotent():
    async def scenario():
        port=None
        async with station() as (box,_,_,port):
            server=box.server
        assert not server.thread.is_alive() and box.server is None
        box.close()
        with socket.socket() as replacement:
            replacement.bind(('127.0.0.1',port))
    asyncio.run(scenario())


def test_direct_password_is_not_echoed_in_plugin_form_or_diagnostics(caplog):
    import probatio as vol
    from custom_components.eos_energiezentrale.flow.plugin_forms import plugin_fields, configured
    values={'password':PASSWORD}
    with patch.dict('os.environ',{},clear=True):
        checked=configured(WALLBOX_DRIVERS['ocpp'],values)
        fields=plugin_fields(WALLBOX_DRIVERS['ocpp'],checked)
        marker,control=next((key,value) for key,value in fields.items() if str(key)=='password')
        assert control.serialize()['selector']['text']['type']=='password'
        assert marker.default is vol.UNDEFINED and not marker.description
        assert PASSWORD not in str([(str(key),key.description,key.default() if callable(key.default) else None)
                                    for key in fields])
    assert PASSWORD not in caplog.text


def test_occupied_port_and_unreadable_tls_files_are_reported_without_secrets(caplog):
    with socket.socket() as occupied, patch.dict('os.environ',{'EOS_OCPP_PASSWORD':PASSWORD}):
        occupied.bind(('127.0.0.1',0));occupied.listen()
        box=WALLBOX_DRIVERS['ocpp'](None,{'port':occupied.getsockname()[1]})
        try:
            with pytest.raises(OCPPError,match='could not start'):
                read(box)
        finally:
            box.close()
    box=WALLBOX_DRIVERS['ocpp'](None,{'password':PASSWORD,'tls_cert':'missing-test-cert','tls_key':'missing-test-key'})
    try:
        with pytest.raises(OCPPError,match='could not start'):
            read(box)
    finally:
        box.close()
    assert 'listener_start' in caplog.text
    assert PASSWORD not in caplog.text and 'missing-test-key' not in caplog.text


def test_a_listener_that_could_not_start_opens_once_the_port_is_free(monkeypatch):
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1',0));occupied.listen()
        box=WALLBOX_DRIVERS['ocpp'](None,{'port':occupied.getsockname()[1],'password':PASSWORD})
        with pytest.raises(OCPPError,match='could not start'):
            read(box)
    try:
        # Not in every cycle, only after a while.
        with pytest.raises(OCPPError,match='could not start'):
            read(box)
        monkeypatch.setattr(_ocpp_server,'START_RETRY_S',0)
        assert read(box).status=='unavailable'
        assert box.read_diagnostics['server_running']
    finally:
        box.close()


def test_invalid_protocol_is_logged_and_disconnection_invalidates_retained_measurements(caplog):
    async def scenario():
        async with station() as (box,cp,_,_):
            await cp._connection.send('not-json')
            await asyncio.sleep(.05)
            state=await asyncio.to_thread(read,box)
            assert state.watts is None and state.status=='unavailable'
            assert box.read_diagnostics['connection_status'] in ('protocol_error','connection_lost')
    asyncio.run(scenario())
    assert 'plugin_unavailable' in caplog.text


def test_a_fault_blocks_positive_limits_but_never_a_pause():
    async def scenario():
        async with station() as (box,cp,_,_):
            state=await asyncio.to_thread(read,box)
            await cp.status('Faulted',error='OtherError')
            with pytest.raises(OCPPError):
                await asyncio.to_thread(box.charge,10,state)
            assert not cp.control()
            await asyncio.to_thread(box.pause,state)
            assert cp.limits()==[[{'start_period':0,'limit':0.,'number_phases':3}]]
            with box.server.changed:
                box.server.last_seen-=181
            await asyncio.to_thread(box.pause,state)
            assert len(cp.limits())==2
    asyncio.run(scenario())


def test_a_running_session_is_recovered_from_meter_values_but_never_a_finished_one():
    async def scenario():
        async with station() as (box,cp,_,_):
            await cp.status('Charging')
            await cp.meter(6900)
            state=await asyncio.to_thread(read,box)
            assert not state.enabled and state.watts==6900
            # Without a known transaction the default profile still limits the running session.
            await asyncio.to_thread(box.charge,10,state)
            assert [command[0] for command in cp.control()]==['profile']
            await cp.meter(6900,transaction_id=123)
            assert box.server.transaction==123 and (await asyncio.to_thread(read,box)).enabled
            await cp.call(call.StopTransaction(transaction_id=123,meter_stop=100,
                timestamp=datetime.now(timezone.utc).isoformat()))
            await cp.meter(0,transaction_id=123)
            assert box.server.transaction is None
    asyncio.run(scenario())


def test_no_vehicle_session_does_not_repeat_an_unchanged_limit():
    async def scenario():
        async with station() as (box,cp,_,_):
            await cp.status('Finishing')
            state=await asyncio.to_thread(read,box)
            for _ in range(3):
                await asyncio.to_thread(box.charge,10,state)
            assert [command[0] for command in cp.control()]==['profile']
            # No session since plugging in: the charger waited too long for a start.
            assert box.idle_reason()=='replug_needed'
    asyncio.run(scenario())


@pytest.mark.parametrize('status,transaction,reason',[
    ('Preparing',None,'access_control'), ('Preparing',5,None), ('SuspendedEV',5,'vehicle_waiting'),
    ('SuspendedEVSE',5,'charger_logic'), ('Finishing',None,'vehicle_complete'), ('Faulted',5,'charger_error'),
    ('Charging',5,None),
])
def test_the_ocpp_status_explains_an_idle_release(status,transaction,reason):
    box=WALLBOX_DRIVERS['ocpp'](None,{'password':PASSWORD})
    box.ocpp_status,box.ocpp_transaction=status,transaction
    assert box.idle_reason()==reason


def test_controller_starts_charging_and_renews_an_unchanged_setpoint():
    from custom_components.eos_energiezentrale.const import DEFAULTS
    from custom_components.eos_energiezentrale.energy.control.controller import Controller
    from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
    from helpers.common import temporary_project_directory
    async def scenario():
        with temporary_project_directory() as directory:
            async with station() as (box,cp,_,_):
                config=SimpleNamespace(directory=directory,wallbox=box,
                    options={**DEFAULTS,'wallbox_type':'ocpp','grid_limit_w':20000},
                    daily=daily_settings({'pv':False,'phase_auto':False},20))
                controller=Controller(None,config)
                controller.vehicle_profile=(11040,4140,(0,1),True)
                live={'solar':0,'grid':0,'battery_charge':0,'battery_discharge':0}
                await asyncio.to_thread(controller.regulate_car,await asyncio.to_thread(read,box),live,
                    6900,False,datetime.now(timezone.utc),1,{})
                await asyncio.gather(*cp.tasks)
                assert cp.transaction is not None
                await cp.meter(6900)
                count=len(cp.limits())
                controller.last_write -= timedelta(seconds=21)
                box.profile_at -= 31
                await asyncio.to_thread(controller.regulate_car,await asyncio.to_thread(read,box),live,
                    6900,False,datetime.now(timezone.utc),22,{})
                assert len(cp.limits())==count+1
                assert controller.close_resources() is None and box.server is None
    asyncio.run(scenario())


def test_wss_uses_a_verified_server_certificate():
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    from helpers.common import temporary_project_directory
    with temporary_project_directory() as directory:
        key=ec.generate_private_key(ec.SECP256R1())
        subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'localhost')])
        now=datetime.now(timezone.utc)
        cert=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
            .not_valid_after(now+timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
            .sign(key,hashes.SHA256()))
        cert_path,key_path=directory/'server.pem',directory/'key.pem'
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        context=ssl.create_default_context(cafile=str(cert_path))
        async def scenario():
            async with station(tls_cert=str(cert_path),tls_key=str(key_path),client_ssl=context) as (box,_,_,_):
                assert (await asyncio.to_thread(read,box)).status=='connected'
        asyncio.run(scenario())
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,serialization.BestAvailableEncryption(b'test-only-key-password')))
        box=WALLBOX_DRIVERS['ocpp'](None,{'password':PASSWORD,'port':unused_port(),
            'tls_cert':str(cert_path),'tls_key':str(key_path)})
        try:
            with pytest.raises(OCPPError,match='could not start'):
                read(box)
        finally:
            box.close()


class Answering:
    """A connected session whose answer to every command is given by the test."""
    def __init__(self, answer):
        self.answer = answer

    async def call(self, message, suppress=True):
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer == 'hang':
            await asyncio.sleep(1)
        return SimpleNamespace(status=self.answer)


@pytest.fixture
def listener():
    from threading import Thread
    server = _ocpp_server.Server({'connector': 1, 'phases': 3, 'max_current': 16})
    server.loop = asyncio.new_event_loop()
    thread = Thread(target=server.loop.run_forever, daemon=True)
    thread.start()
    yield server
    server.loop.call_soon_threadsafe(server.loop.stop)
    thread.join(timeout=2)
    server.loop.close()


def test_a_command_without_listener_or_connection_is_refused_before_sending():
    server = _ocpp_server.Server({'connector': 1, 'phases': 3, 'max_current': 16})
    with pytest.raises(OCPPError, match='listener is unavailable'):
        server.request(call.ClearChargingProfile())
    server.closed = True
    with pytest.raises(OCPPError, match='listener is closed'):
        server.start('secret')


@pytest.mark.parametrize('answer,reason', [
    (None, 'ocpp_not_connected'),
    ('Rejected', 'ocpp_command_rejected'),
    (_ocpp_server.ProtocolError('refused'), 'ocpp_command_rejected'),
    (RuntimeError('broken socket'), 'device_api_error'),
    ('hang', 'ocpp_command_timeout'),
], ids=['not_connected', 'rejected', 'protocol_error', 'transport_error', 'timeout'])
def test_every_unconfirmed_command_becomes_a_typed_failure(listener, monkeypatch, answer, reason):
    monkeypatch.setattr(_ocpp_server, 'COMMAND_TIMEOUT_S', .1)
    listener.session = None if answer is None else Answering(answer)
    with pytest.raises(OCPPError) as error:
        listener.request(call.ClearChargingProfile())
    assert error.value.reason == reason


def test_a_positive_command_needs_a_healthy_charge_point(listener):
    listener.session = Answering('Accepted')
    # An accepted clear command is confirmed, but starting needs fresh measurements.
    assert listener.request(call.ClearChargingProfile()).status == 'Accepted'
    with pytest.raises(OCPPError) as error:
        listener.request(call.RemoteStartTransaction(id_tag='eos', connector_id=1))
    assert error.value.reason == 'ocpp_unsafe_state'


def test_the_write_monitor_hears_confirmed_commands_without_the_rfid_tag():
    configuration={'SupportedFeatureProfiles':'Core,SmartCharging','MeterValuesSampledData':'Energy.Active.Import.Register',
        'MeterValueSampleInterval':'60'}
    async def scenario():
        reported=[]
        async with station(configuration=configuration, boot=False) as (box,cp,_,_):
            box.write_listener=lambda *values: reported.append(values)
            await cp.call(call.BootNotification(charge_point_vendor='Simulator',charge_point_model='Test'))
            await until(lambda: box.server.setup_state != 'pending')
            assert ('meter_config','MeterValuesSampledData') in reported
            await cp.status('Preparing')
            await cp.meter(0)
            reported.clear()
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            assert reported == [('charging_profile','10 A'),('remote_start',True)]
            await asyncio.gather(*cp.tasks)
            # A rejected limit changes nothing and is not counted.
            reported.clear()
            cp.profile_status='Rejected'
            await cp.meter(6900)
            state=await asyncio.to_thread(read,box)
            with pytest.raises(OCPPError):
                await asyncio.to_thread(box.charge,8,state)
            assert reported == []
    asyncio.run(scenario())


@pytest.mark.parametrize('answer,counted', [
    (None, False), ('Rejected', False), (RuntimeError('broken socket'), True), ('hang', True),
], ids=['not_connected', 'rejected', 'transport_error', 'timeout'])
def test_the_write_monitor_counts_a_command_whose_answer_is_lost(listener, monkeypatch, answer, counted):
    monkeypatch.setattr(_ocpp_server, 'COMMAND_TIMEOUT_S', .1)
    reported = []
    listener.on_write = lambda *values: reported.append(values)
    listener.session = None if answer is None else Answering(answer)
    message = call.SetChargingProfile(connector_id=1, cs_charging_profiles={
        'chargingSchedule': {'chargingRateUnit': 'W', 'chargingSchedulePeriod': [{'startPeriod': 0, 'limit': 0.}]}})
    with pytest.raises(OCPPError):
        listener.request(message)
    assert reported == ([('charging_profile', '0 W')] if counted else [])


SWITCHING = {'SupportedFeatureProfiles':'Core,SmartCharging,RemoteTrigger',
    'MeterValuesSampledData':'Power.Active.Import,Current.Import', 'MeterValueSampleInterval':'10'}


async def legs(cp, *watts, names=('L1','L2','L3'), measurand='Power.Active.Import', unit='W', total=None):
    values = [{'measurand':measurand, 'phase':name, 'value':str(value), 'unit':unit}
              for name, value in zip(names, watts, strict=False)]
    if total is not None:
        values.append({'measurand':'Power.Active.Import','value':str(total),'unit':'W'})
    await cp.call(call.MeterValues(connector_id=1, meter_value=[
        {'timestamp':datetime.now(timezone.utc).isoformat(), 'sampledValue':values}]))


async def sampled(box, cp, *watts, **kwargs):
    await legs(cp, *watts, **kwargs)
    return await asyncio.to_thread(read, box)


@asynccontextmanager
async def switching_station(monkeypatch, configuration=None, **params):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    monkeypatch.setattr(plugin, 'PHASE_SETTLE_S', 0)
    async with station(configuration=configuration or SWITCHING, phase_switching=True, **params) as (box,cp,_,_):
        await asyncio.to_thread(box.charge, 10, await asyncio.to_thread(read,box))
        await asyncio.gather(*cp.tasks)
        yield box, cp, await sampled(box, cp, 2300, 2300, 2300)


async def switch(box, cp, phases, state):
    """Pause, idle measurement, request; returns the reading control continues with."""
    assert await asyncio.to_thread(box.phase, phases, state) is False
    state = await sampled(box, cp, 0, 0, 0)
    assert await asyncio.to_thread(box.phase, phases, state) is False
    state = await asyncio.to_thread(read, box)
    assert await asyncio.to_thread(box.phase, phases, state) is True
    return state


def test_phases_switch_only_while_idle_and_measurements_confirm_them(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            assert box.features.phase_switching and state.phases == 3 and state.max_phases == 3
            count = len(cp.limits())
            assert await asyncio.to_thread(box.phase,1,state) is False
            assert cp.limits()[count:] == [[{'start_period':0,'limit':0.,'number_phases':3}]]
            # The vehicle still draws power: the relay is not asked to switch.
            state = await sampled(box,cp,900,900,900)
            assert await asyncio.to_thread(box.phase,1,state) is False
            assert len(cp.limits()) == count+1
            state = await sampled(box,cp,0,0,0)
            assert await asyncio.to_thread(box.phase,1,state) is False
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':1}]
            state = await asyncio.to_thread(read,box)
            assert state.phases == 1 and state.max_phases == 3 and not state.enabled
            assert await asyncio.to_thread(box.phase,1,state) is True
            # Not proven yet: the least current, as the charger may still use three phases.
            await asyncio.to_thread(box.charge,16,state)
            assert cp.limits()[-1][0] == {'start_period':0,'limit':6.,'number_phases':1}
            for _ in range(2):
                state = await sampled(box,cp,1380,0,0)
            await asyncio.to_thread(box.charge,16,state)
            assert cp.limits()[-1][0] == {'start_period':0,'limit':16.,'number_phases':1}
            assert box.phase_problem is None
            state = await switch(box,cp,3,await sampled(box,cp,3680,0,0))
            await asyncio.to_thread(box.charge,16,state)
            assert cp.limits()[-1][0] == {'start_period':0,'limit':16.,'number_phases':3}
            assert 'stop' not in [command[0] for command in cp.commands]
    asyncio.run(scenario())


def test_a_switch_the_charger_ignored_is_noticed_and_not_repeated_until_unplugged(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            state = await switch(box,cp,1,state)
            await asyncio.to_thread(box.charge,10,state)
            for _ in range(2):
                state = await sampled(box,cp,1380,1380,1380)
            assert state.phases == 3 and state.watts == 4140
            assert box.phase_problem == 'unconfirmed' and not box.features.phase_switching
            with pytest.raises(UnsupportedFeature):
                box.phase(1,state)
            # Should the relay follow later after all, it must not do so under load: pause, then three phases.
            await asyncio.to_thread(box.charge,8,state)
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':1}]
            await asyncio.to_thread(box.charge,8,await sampled(box,cp,0,0,0))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':8.,'number_phases':3}
            await cp.status('Available')
            await asyncio.to_thread(read,box)
            assert box.phase_problem is None and box.features.phase_switching
    asyncio.run(scenario())


def test_a_confirmed_single_phase_is_given_up_when_three_phases_draw_power_later(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            for _ in range(2):
                state = await sampled(box,cp,1380,0,0)
            assert state.phases == 1
            # Between reading and command the charger went back to three phases.
            for _ in range(2):
                await legs(cp,1380,1380,1380)
            await asyncio.to_thread(box.charge,16,state)
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':1}]
            assert (await asyncio.to_thread(read,box)).phases == 3 and box.phase_problem == 'unconfirmed'
    asyncio.run(scenario())


@pytest.mark.parametrize('requested,measure,used',[
    (1, {'total':1380}, 3),
    (3, {'watts':(3680,0,0)}, 1),
], ids=['no_phase_readings','vehicle_or_charger_on_one_phase'])
def test_without_confirmation_in_time_control_continues_with_safe_phases(monkeypatch,requested,measure,used):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            if requested == 3:
                await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
                for _ in range(2):
                    state = await sampled(box,cp,1380,0,0)
            await asyncio.to_thread(box.charge,10,await switch(box,cp,requested,state))
            watts, total = measure.get('watts',()), measure.get('total')
            state = await sampled(box,cp,*watts,total=total)
            assert state.phases == requested and box.phase_problem is None
            monkeypatch.setattr(_ocpp_server,'PHASE_CONFIRM_S',0)
            state = await sampled(box,cp,*watts,total=total)
            assert state.phases == used and box.phase_problem == 'unconfirmed'
    asyncio.run(scenario())


def test_a_vehicle_that_never_stops_keeps_its_phases(monkeypatch):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            assert await asyncio.to_thread(box.phase,1,state) is False
            monkeypatch.setattr(plugin,'PHASE_IDLE_WAIT_S',0)
            assert await asyncio.to_thread(box.phase,1,await sampled(box,cp,2300,2300,2300)) is False
            assert (await asyncio.to_thread(read,box)).phases == 3 and box.phase_problem == 'unconfirmed'
            assert all(period['number_phases'] == 3 for profile in cp.limits() for period in profile)
    asyncio.run(scenario())


def test_a_charger_that_leaves_out_unused_phases_still_confirms_the_switch(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            for _ in range(2):
                state = await sampled(box,cp,1380,names=('L1-N',))
            assert state.watts == 1380 and state.phases == 1 and not box.server.phases_pending
    asyncio.run(scenario())


def test_currents_per_phase_confirm_the_switch_beside_a_total_power(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            for _ in range(2):
                state = await sampled(box,cp,6,0,0,measurand='Current.Import',unit='A',total=1380)
            assert state.watts == 1380 and not box.server.phases_pending
    asyncio.run(scenario())


@pytest.mark.parametrize('known',[True,False],ids=['transaction','unknown_transaction'])
def test_a_charge_found_after_a_restart_is_paused_before_phases_are_requested(monkeypatch,known):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    monkeypatch.setattr(plugin,'PHASE_SETTLE_S',0)
    async def scenario():
        async with station(configuration=SWITCHING, phase_switching=True) as (box,cp,_,_):
            await cp.status('Charging')
            await cp.meter(1380, **({'transaction_id':7} if known else {}))
            state = await sampled(box,cp,1380,0,0)
            await asyncio.to_thread(box.charge,10,state)
            # The relay keeps its measured position while the vehicle draws power.
            assert cp.limits() == [[{'start_period':0,'limit':0.,'number_phases':1}]]
            await asyncio.to_thread(box.charge,10,await sampled(box,cp,0,0,0))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':10.,'number_phases':3}
    asyncio.run(scenario())


def test_after_a_charger_reboot_one_phase_is_requested_again_only_while_idle(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            for _ in range(2):
                state = await sampled(box,cp,1380,0,0)
            await cp.call(call.BootNotification(charge_point_vendor='Simulator',charge_point_model='Test'))
            await cp.status('Charging')
            state = await sampled(box,cp,2300,2300,2300)
            await asyncio.to_thread(box.charge,10,state)
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':3}]
            await asyncio.to_thread(box.charge,10,await sampled(box,cp,0,0,0))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':6.,'number_phases':1}
    asyncio.run(scenario())


def test_without_phase_switching_a_reboot_never_lowers_the_current_of_a_single_phase_wallbox():
    async def scenario():
        async with station(phases='1') as (box,cp,_,_):
            await asyncio.to_thread(box.charge,16,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            await cp.call(call.BootNotification(charge_point_vendor='Simulator',charge_point_model='Test'))
            await cp.status('Charging')
            await cp.meter(3680)
            await asyncio.to_thread(box.charge,16,await asyncio.to_thread(read,box))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':16.,'number_phases':1}
    asyncio.run(scenario())


def test_a_charger_that_rejects_one_phase_continues_on_three(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            assert await asyncio.to_thread(box.phase,1,state) is False
            state = await sampled(box,cp,0,0,0)
            cp.profile_status = 'Rejected'
            assert await asyncio.to_thread(box.phase,1,state) is False
            cp.profile_status = 'Accepted'
            state = await asyncio.to_thread(read,box)
            assert state.phases == 3 and box.phase_problem == 'unconfirmed' and not box.features.phase_switching
            await asyncio.to_thread(box.charge,8,state)
            assert cp.limits()[-1][0] == {'start_period':0,'limit':8.,'number_phases':3}
    asyncio.run(scenario())


def test_a_switch_after_which_no_power_flows_falls_back_to_three_phases(monkeypatch):
    # An ignored switch leaves a limit in watts below 6 A per phase: the vehicle cannot start.
    async def scenario():
        async with switching_station(monkeypatch,
                configuration={**SWITCHING,'ChargingScheduleAllowedChargingRateUnit':'Power'}) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            assert (await sampled(box,cp,0,0,0)).phases == 1 and box.phase_problem is None
            monkeypatch.setattr(_ocpp_server,'PHASE_NO_POWER_S',0)
            assert (await sampled(box,cp,0,0,0)).phases == 3 and box.phase_problem == 'unconfirmed'
    asyncio.run(scenario())


def test_only_charging_time_counts_towards_the_confirmation(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            for _ in range(2):
                state = await sampled(box,cp,1380,0,0)
            await asyncio.to_thread(box.charge,10,await switch(box,cp,3,state))
            await sampled(box,cp,2300,0,0)  # One phase after the other.
            await sampled(box,cp,0,0,0)     # The vehicle waits, longer than the time for a confirmation.
            monkeypatch.setattr(_ocpp_server,'PHASE_CONFIRM_S',0)
            await sampled(box,cp,2300,0,0)
            assert box.phase_problem is None
    asyncio.run(scenario())


def test_power_and_currents_in_separate_messages_confirm_the_switch(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            for _ in range(2):
                await cp.meter(1380)
                await legs(cp,6,0,0,measurand='Current.Import',unit='A')
            await asyncio.to_thread(read,box)
            assert not box.server.phases_pending and box.phase_problem is None
    asyncio.run(scenario())


async def on_one_phase(box, cp, state):
    await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
    for _ in range(2):
        state = await sampled(box,cp,1380,0,0)
    return state


def test_a_pause_after_a_reconnect_keeps_the_requested_phases(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            state = await on_one_phase(box,cp,state)
            with box.server.changed:
                box.server.limit = None
                box.server.doubt_phases()  # As the listener does for a new connection.
            await asyncio.to_thread(box.pause,state)
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':1}]
    asyncio.run(scenario())


def test_a_charger_that_refuses_one_phase_can_still_be_stopped():
    async def scenario():
        async with station(configuration=SWITCHING, phase_switching=True) as (box,cp,_,_):
            await cp.status('Charging')
            state = await sampled(box,cp,3680,0,0)
            accept = box.server.request
            def request(message):
                if message.cs_charging_profiles['chargingSchedule']['chargingSchedulePeriod'][0]['numberPhases'] == 1:
                    raise OCPPError('rejected', reason='ocpp_command_rejected')
                return accept(message)
            box.server.request = request
            await asyncio.to_thread(box.pause,state)
            assert cp.limits() == [[{'start_period':0,'limit':0.,'number_phases':3}]]
            assert (await asyncio.to_thread(read,box)).phases == 3 and box.phase_problem == 'unconfirmed'
    asyncio.run(scenario())


def test_a_single_phase_vehicle_gets_enough_watts_on_three_phases(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch,
                configuration={**SWITCHING,'ChargingScheduleAllowedChargingRateUnit':'Power'}) as (box,cp,state):
            state = await on_one_phase(box,cp,state)
            await asyncio.to_thread(box.charge,10,await switch(box,cp,3,state))
            await sampled(box,cp,2300,0,0)
            monkeypatch.setattr(_ocpp_server,'PHASE_CONFIRM_S',0)
            state = await sampled(box,cp,2300,0,0)
            assert state.phases == 1
            # 3680 W on three phases are less than 6 A each: the vehicle stops.
            await asyncio.to_thread(box.charge,16,state)
            await sampled(box,cp,0,0,0)
            monkeypatch.setattr(_ocpp_server,'PHASE_NO_POWER_S',0)
            state = await sampled(box,cp,0,0,0)
            assert state.phases == 3
            await asyncio.to_thread(box.charge,6,state)
            assert cp.limits()[-1][0] == {'start_period':0,'limit':4140.,'number_phases':3}
    asyncio.run(scenario())


def test_three_phases_seen_during_a_pause_make_later_single_readings_usable(monkeypatch):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    monkeypatch.setattr(plugin,'PHASE_SETTLE_S',0)
    async def scenario():
        async with station(configuration=SWITCHING, phase_switching=True) as (box,cp,_,_):
            await asyncio.to_thread(box.pause,await asyncio.to_thread(read,box))
            state = await sampled(box,cp,0,0,0)
            assert await asyncio.to_thread(box.phase,1,state) is False
            await asyncio.to_thread(box.charge,6,await asyncio.to_thread(read,box))
            await asyncio.gather(*cp.tasks)
            assert (await sampled(box,cp,1380,names=('L1',))).watts == 1380
    asyncio.run(scenario())


def test_a_vehicle_that_ignores_the_pause_keeps_its_measured_phase(monkeypatch):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    async def scenario():
        async with station(configuration=SWITCHING, phase_switching=True) as (box,cp,_,_):
            await cp.status('Charging')
            await asyncio.to_thread(box.charge,10,await sampled(box,cp,1380,0,0))
            monkeypatch.setattr(plugin,'PHASE_IDLE_WAIT_S',0)
            await asyncio.to_thread(box.charge,10,await sampled(box,cp,1380,0,0))
            assert all(period['number_phases'] == 1 for profile in cp.limits() for period in profile)
            assert cp.limits()[-1][0]['limit'] > 0
    asyncio.run(scenario())


def test_an_unproven_switch_does_not_repeat_the_profile_of_a_finished_vehicle(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            await cp.call(call.StopTransaction(transaction_id=cp.transaction, meter_stop=1,
                timestamp=datetime.now(timezone.utc).isoformat()))
            await cp.status('Finishing')
            count = len(cp.limits())
            await asyncio.to_thread(box.charge,10,await asyncio.to_thread(read,box))
            assert len(cp.limits()) == count
    asyncio.run(scenario())


def test_a_reboot_during_the_switch_leaves_the_relay_unknown(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            assert await asyncio.to_thread(box.phase,1,state) is False
            state = await sampled(box,cp,0,0,0)
            send = box.server.request
            def request(message):
                result = send(message)
                with box.server.changed:
                    box.server.doubt_phases(rebooted=True)
                return result
            box.server.request = request
            assert await asyncio.to_thread(box.phase,1,state) is False
            box.server.request = send
            await asyncio.to_thread(box.charge,10,await sampled(box,cp,1380,1380,1380))
            assert cp.limits()[-1][0]['limit'] == 0
    asyncio.run(scenario())


def test_the_next_vehicle_starts_with_three_phases_after_an_idle_pause(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await on_one_phase(box,cp,state)
            await cp.status('Available')
            state = await asyncio.to_thread(read,box)
            assert state.phases == 3 and box.phase_problem is None
            await cp.status('Charging')
            await asyncio.to_thread(box.charge,16,await sampled(box,cp,2300,0,0))
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':1}]
            await asyncio.to_thread(box.charge,16,await sampled(box,cp,0,0,0))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':16.,'number_phases':3}
    asyncio.run(scenario())


@pytest.mark.parametrize('reconnected',[False,True])
def test_the_next_vehicle_is_measured_while_the_relay_is_still_on_one_phase(monkeypatch,reconnected):
    # This charger leaves out switched-off phases and starts the session itself.
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await on_one_phase(box,cp,state)
            await cp.status('Available')
            if reconnected:
                with box.server.changed:
                    box.server.doubt_phases()
            await cp.status('Charging')
            state = await sampled(box,cp,2300,names=('L1',))
            assert state.watts == 2300 and state.phases == 3
            await asyncio.to_thread(box.charge,16,state)
            await asyncio.to_thread(box.charge,16,await sampled(box,cp,0,names=('L1',)))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':16.,'number_phases':3}
    asyncio.run(scenario())


def test_after_giving_up_without_power_a_charger_that_leaves_out_phases_returns_to_three(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            with box.server.changed:
                # The vehicle drew nothing for too long (``watch_phases``).
                box.server.reject_phases(3,3)
            state = await sampled(box,cp,0,names=('L1',))
            assert state.watts == 0 and state.phases == 3 and box.phase_problem == 'unconfirmed'
            await asyncio.to_thread(box.charge,16,state)
            await asyncio.to_thread(box.charge,16,await sampled(box,cp,0,names=('L1',)))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':16.,'number_phases':3}
    asyncio.run(scenario())


def test_the_standby_power_of_a_wallbox_does_not_prevent_the_switch(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            assert await asyncio.to_thread(box.phase,1,state) is False
            assert await asyncio.to_thread(box.phase,1,await sampled(box,cp,40,0,0)) is False
            assert cp.limits()[-1] == [{'start_period':0,'limit':0.,'number_phases':1}]
    asyncio.run(scenario())


def test_giving_up_an_unmeasured_switch_calculates_with_three_phases(monkeypatch):
    from custom_components.eos_energiezentrale.energy.plugins import ocpp as plugin
    async def scenario():
        async with switching_station(monkeypatch) as (box,cp,state):
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            state = await sampled(box,cp,total=4140)
            assert await asyncio.to_thread(box.phase,3,state) is False
            monkeypatch.setattr(plugin,'PHASE_IDLE_WAIT_S',0)
            assert await asyncio.to_thread(box.phase,3,await sampled(box,cp,total=4140)) is False
            state = await asyncio.to_thread(read,box)
            assert state.phases == 3 and box.phase_problem == 'unconfirmed'
            # Under load the relay is left alone.
            assert cp.limits()[-1][0]['number_phases'] == 1
    asyncio.run(scenario())


def test_a_watt_profile_follows_the_requested_phases(monkeypatch):
    async def scenario():
        async with switching_station(monkeypatch,
                configuration={**SWITCHING,'ChargingScheduleAllowedChargingRateUnit':'Power'}) as (box,cp,state):
            assert cp.limits()[-1][0] == {'start_period':0,'limit':6900.,'number_phases':3}
            await asyncio.to_thread(box.charge,10,await switch(box,cp,1,state))
            assert cp.limits()[-1][0] == {'start_period':0,'limit':1380.,'number_phases':1}
    asyncio.run(scenario())


@pytest.mark.parametrize('reported,problem',[('false','unsupported'),('true',None),(None,None)])
def test_only_a_charger_that_denies_switching_overrides_the_setting(reported,problem):
    configuration = {**SWITCHING, **({'ConnectorSwitch3to1PhaseSupported':reported} if reported else {})}
    async def scenario():
        async with station(configuration=configuration, phase_switching=True) as (box,cp,_,_):
            state = await sampled(box,cp,1380,0,0)
            assert box.phase_problem == problem and box.features.phase_switching is (problem is None)
            assert state.phases == 3
    asyncio.run(scenario())


def test_phase_readings_are_requested_only_with_phase_switching():
    configuration = {**SWITCHING, 'MeterValuesSampledData':'Power.Active.Import,SoC'}
    async def changes(**params):
        async with station(configuration=configuration, **params) as (_,cp,_,_):
            return ([command[1:] for command in cp.commands if command[0] == 'change_configuration'],
                    next(command[1] for command in cp.commands if command[0] == 'get_configuration'))
    changed, keys = asyncio.run(changes(phase_switching=True))
    assert changed == [('MeterValuesSampledData','Power.Active.Import,SoC,Current.Import')]
    assert 'ConnectorSwitch3to1PhaseSupported' in keys
    changed, keys = asyncio.run(changes())
    assert changed == [] and 'ConnectorSwitch3to1PhaseSupported' not in keys


def test_the_controller_charges_on_one_phase_when_the_surplus_is_too_small_for_three(monkeypatch):
    from custom_components.eos_energiezentrale.const import DEFAULTS
    from custom_components.eos_energiezentrale.energy.control.controller import Controller
    from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
    from helpers.common import temporary_project_directory
    async def scenario():
        with temporary_project_directory() as directory:
            async with switching_station(monkeypatch) as (box,cp,state):
                config=SimpleNamespace(directory=directory,wallbox=box,
                    options={**DEFAULTS,'wallbox_type':'ocpp','grid_limit_w':20000},
                    daily=daily_settings({'pv':False,'phase_auto':True},20))
                controller=Controller(None,config)
                controller.vehicle_profile=(11040,1380,(0,1),True)
                live={'solar':0,'grid':0,'battery_charge':0,'battery_discharge':0}
                for clock in (1,30,60,90):
                    controller.last_write=None
                    await asyncio.to_thread(controller.regulate_car,state,live,2300,False,
                        datetime.now(timezone.utc),clock,{})
                    state = await (sampled(box,cp,0,0,0) if box.server.limit == 0 else sampled(box,cp,1380,0,0))
                assert cp.limits()[-1][0]['number_phases'] == 1 and cp.limits()[-1][0]['limit'] >= 6
                box.phase_problem = 'unconfirmed'
                assert controller.visible_errors(datetime.now(timezone.utc))['wallbox_phases_unconfirmed'] == 'PhaseSwitching'
                assert controller.close_resources() is None
    asyncio.run(scenario())
