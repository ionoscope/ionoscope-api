from datetime import datetime, UTC
from fastapi.testclient import TestClient
from app.main import app
from app.config import Settings
from app.observations import read_observations
import asyncio


def test_history_without_current_forecast_or_active_station(monkeypatch):
    async def records(base, path, settings):
        assert 'allow_partial=true' in path and 'include_inactive=true' in path
        return {'station': 'DB049', 'records': [
            {'station': 'DB049', 'timestamp': '2026-11-27T10:00:00Z',
             'observation_timestamp': '2026-11-27T10:07:00Z',
             'current_fof2_available': True, 'features': {'foF2': 5.2}},
            {'station': 'DB049', 'timestamp': '2026-11-27T10:15:00Z',
             'current_fof2_available': False, 'features': {'foF2': 9}},
        ]}
    monkeypatch.setattr('app.observations.get_json', records)
    result = asyncio.run(read_observations('DB049', datetime(2026, 11, 27, 10, tzinfo=UTC),
        datetime(2026, 11, 27, 10, 30, tzinfo=UTC), Settings()))
    assert [p.value for p in result.observed] == [5.2, None, None]


def test_endpoint_does_not_call_ml_or_require_active_station(monkeypatch):
    async def empty(base, path, settings):
        assert '/features/DB049?' in path
        return {'station': 'DB049', 'records': []}
    monkeypatch.setattr('app.observations.get_json', empty)
    response = TestClient(app).get('/api/v1/observations/db049')
    assert response.status_code == 200
    assert response.json()['station'] == 'DB049'
    assert all(p['value'] is None for p in response.json()['observed'])


def test_mismatched_station_is_rejected(monkeypatch):
    async def wrong(*args):
        return {'station': 'OTHER', 'records': []}
    monkeypatch.setattr('app.observations.get_json', wrong)
    assert TestClient(app).get('/api/v1/observations/DB049').status_code == 502
