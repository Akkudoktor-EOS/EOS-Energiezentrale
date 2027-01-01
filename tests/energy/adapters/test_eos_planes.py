from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.adapters import eos_api


@pytest.mark.parametrize('configuration, planes', (
    ({'pvforecast': {'planes': [{'name': 'Dach', 'peakpower': 3.5, 'inverter_paco': 3000, 'surface_tilt': 35,
                                 'surface_azimuth': 90, 'trackingtype': 0}, {'peakpower': 0}, {'name': 'Aus'}]}},
     [('Dach', 3.5, 3., 35., 90.)]),
    ({'pvforecast': {'planes': [{'peakpower': 2, 'surface_tilt': 35}]}}, [('', 2., None, None, None)]),
    ({'pvforecast': {'planes': [{'peakpower': 2, 'inverter_paco': None, 'surface_tilt': 35, 'surface_azimuth': 180,
                                 'trackingtype': 2}, {'peakpower': 1, 'inverter_paco': 0, 'surface_tilt': 35,
                                                      'surface_azimuth': 180, 'optimalangles': True}]}},
     [('', 2., None, None, None), ('', 1., None, None, None)]),
    ({'pvforecast': {}}, []),
    ({}, []),
    (None, []),
))
def test_the_entered_parts_of_the_pv_system_are_read(configuration, planes):
    with patch.object(eos_api, 'request', return_value=configuration) as request:
        assert eos_api.EOS('http://eos.invalid:8503').pv_planes() == planes
    assert request.call_args.args[0].endswith('/v1/config')


@pytest.mark.parametrize('tariff, series, sells', (
    ({'direct_marketing_enabled': True, 'provider': 'FeedInTariffSMARD'}, [], True),
    ({'provider': 'FeedInTariffFixed'}, [8, 9], False),
    ({'provider': 'FeedInTariffSMARD'}, [8, 8], False),
    ({'provider': 'FeedInTariffEnergyCharts'}, [8, 12], True),
    ({'provider': 'FeedInTariffSMARD'}, [], False),
    ({}, [8, 12], False),
    (None, [8, 12], False),
))
def test_whether_the_exchange_pays_the_feed_in(tariff, series, sells):
    eos = eos_api.EOS('http://eos.invalid:8503')
    with patch.object(eos_api, 'request', return_value={'feedintariff': tariff}), \
            patch.object(eos, 'feedin_accounting', return_value={'series': [{'price_ct': value} for value in series]}):
        assert eos.sells_at_market_price(None) is sells
