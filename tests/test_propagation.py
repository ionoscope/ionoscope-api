from datetime import datetime

import pytest

from app.propagation import configuration, missing_inputs, parse_report
from app.role_context import TaskProfile


@pytest.fixture
def profile():
    return TaskProfile(latitude=55.75, longitude=37.58, rx_latitude=52.48, rx_longitude=-1.89,
                       session_time=datetime.fromisoformat('2026-11-28T21:00:00+03:00'),
                       allowed_channels_mhz=[3.502], power_w=100, tx_antenna='isotropic',
                       rx_antenna='isotropic', tx_gain_dbi=0, rx_gain_dbi=0, bandwidth_hz=3000,
                       required_snr_db=10, smoothed_ssn=80, noise_environment='RESIDENTIAL',
                       modulation='ANALOG', required_reliability_percent=90)


def test_path_inputs_are_explicit(profile):
    assert not missing_inputs(profile)
    config = configuration(profile, '/opt/itur/data')
    assert 'Path.txpower -10.0\n' in config
    assert 'Path.hour 19\n' in config
    assert 'Path.frequency 3.502000\n' in config
    profile.modulation = 'DIGITAL'
    assert len(missing_inputs(profile)) == 6


def test_path_retains_input_precision_and_checks_epoch(profile):
    header = 'month,hour,frequency,BMUF,SNR,BCR\n'
    assert parse_report(header + '11,19,3.50,8.2,30,99', profile)[0]['frequency_mhz'] == 3.502
    for line in ['', '11,19,7,8.2,30,99', '11,20,3.50,8.2,30,99', '11,19,3.50,8.2,nan,99']:
        with pytest.raises(ValueError):
            parse_report(header + line, profile)
