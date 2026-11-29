from datetime import UTC, datetime

import pytest

from app.space_weather import parse_advisory, parse_drap, parse_goes, parse_kp, parse_roti, parse_tec

NOW = datetime(2026, 11, 28, 12, 5, tzinfo=UTC)
AT = '2026-11-28T12:00:00Z'


def test_kp_does_not_promote_future_or_old_samples():
    rows = [{'time_tag': '2026-11-28T06:00:00Z', 'Kp': 2},
            {'time_tag': '2026-11-28T15:00:00Z', 'Kp': 8}]
    metric = parse_kp(rows, NOW)
    assert (metric['value'], metric['status']) == (2, 'stale')


def test_xray_uses_clean_long_band_only():
    sample = dict(time_tag=AT, energy='0.1-0.8nm', flux=3e-6)
    rows = [sample, dict(sample, flux=9, energy='0.05-0.4nm'),
            dict(sample, flux=7, electron_contaminaton=True)]
    assert parse_goes(rows, NOW, 'xray')['value'] == 3e-6


def test_drap_retains_warning_and_grid_frequency():
    source = '# Product Valid At : 2026-11-28 12:00 UTC\n# Proton Warning : DELAYED\n -178 -174\n89 | 0 4.2'
    metric = parse_drap(source, NOW, 88.9, -173)
    assert (metric['kind'], metric['value'], metric['warnings']) == ('modeled_haf_1db', 4.2, ['DELAYED'])


def test_tec_background_across_date_line():
    cell = dict(geometry=dict(type='Point', coordinates=[180, 0]), properties=dict(tec=10, quality_flag=0))
    metric = parse_tec(dict(time_tag=AT, features=[cell]), NOW, 0, -179.9, 'test')
    assert (metric['quality_flag'], metric['value']) == (0, 10)


def test_roti_distinguishes_measured_zero_from_missing_coverage():
    link = dict(geometry=dict(coordinates=[14.4, 50.1]), properties=dict(roti=0))
    source = dict(metadata=dict(temporal_coverage=dict(end_time=AT),
                                integrated_gnss_stations=dict(features=[link])))
    measured = parse_roti(source, NOW, 50, 14)
    assert (measured['status'], measured['value'], measured['link_count']) == ('current', 0, 1)
    missing = parse_roti(source, NOW, 52, 14)
    assert missing['status'] == 'no_coverage' and 'value' not in missing


@pytest.mark.parametrize(('tail', 'status'), [
    ('NXT ADVISORY: 20261128/1400Z', 'current'),
    ('NXT ADVISORY: WILL BE ISSUED BY 20261128/1203Z', 'stale'),
    ('NXT ADVISORY: NO FURTHER ADVISORIES=', 'ended'),
    ('STATUS: TEST', 'test'),
])
def test_advisory_status_and_scope(tail, status):
    item = parse_advisory('SWX ADVISORY\nDTG: 20261128/1200Z\n' + tail, 'test', NOW)
    assert item['status'] == status
    assert item['applicability'] == 'not_assessed'
