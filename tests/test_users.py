"""Exercise account administration and the API's session and ownership boundaries."""

import asyncio
import base64
import hashlib
import sqlite3
import subprocess
import sys
from http.cookies import SimpleCookie

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app


AUTH = '/api/v1/auth'
ME = '/api/v1/me'
EMAIL = 'first@example.com'
PASSWORD = 'a long test password'
BASE_URL = 'https://example.com'


@pytest.fixture
def auth_db(monkeypatch, tmp_path):
    path = tmp_path / 'auth' / 'users.db'
    monkeypatch.setenv('IONOSCOPE_AUTH_DB_PATH', str(path))
    monkeypatch.delenv('IONOSCOPE_COOKIE_SECURE', raising=False)
    return path


def cli(*args):
    return subprocess.run([sys.executable, '-m', 'app.users', *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def invite(email=EMAIL, command='invite'):
    url = cli(command, email, '--base-url', BASE_URL + '/')
    assert url.startswith(BASE_URL + '/invite/')
    return url.rsplit('/', 1)[1]


def accept(client, email=EMAIL):
    response = client.post(f'{AUTH}/invite/{invite(email)}', json={'password': PASSWORD})
    assert response.status_code == 200
    assert response.json() == {'email': email}
    return response


def check_error(response, status, code):
    assert response.status_code == status
    detail = response.json()['detail']
    assert detail['code'] == code
    assert detail['message']


def test_invite_validation_reuse_and_replacement(auth_db):
    client = TestClient(app, base_url=BASE_URL)
    old_token = invite()
    token = invite()
    for invalid in (old_token, 'unknown'):
        check_error(client.get(f'{AUTH}/invite/{invalid}'), 404, 'invite_invalid')
        check_error(client.post(f'{AUTH}/invite/{invalid}', json={'password': PASSWORD}), 404, 'invite_invalid')

    path = f'{AUTH}/invite/{token}'
    assert client.get(path).json() == {'email': EMAIL}
    check_error(client.post(path, json={'password': 'a' * 11}), 422, 'invalid_request')
    response = client.post(path, json={'password': 'a' * 12})
    assert response.status_code == 200
    assert response.json() == {'email': EMAIL}
    assert client.get(f'{AUTH}/me').json() == {'email': EMAIL}
    check_error(client.get(path), 404, 'invite_invalid')
    check_error(client.post(path, json={'password': PASSWORD}), 404, 'invite_invalid')


def test_invite_expiry(auth_db, monkeypatch):
    path = f'{AUTH}/invite/{invite()}'
    client = TestClient(app, base_url=BASE_URL)
    assert client.get(path).status_code == 200
    from app import auth_store
    now = auth_store.time()
    monkeypatch.setattr(auth_store, 'time', lambda: now + 24 * 60 * 60)
    check_error(client.get(path), 404, 'invite_invalid')
    check_error(client.post(path, json={'password': PASSWORD}), 404, 'invite_invalid')


@pytest.mark.parametrize('secure', [True, False])
def test_login_cookie_session_and_logout(auth_db, monkeypatch, secure):
    if not secure:
        monkeypatch.setenv('IONOSCOPE_COOKIE_SECURE', 'false')
    client = TestClient(app, base_url=BASE_URL if secure else 'http://example.com')
    anonymous = client.get(f'{AUTH}/check')
    assert anonymous.status_code == 401
    check_error(client.get(f'{AUTH}/me'), 401, 'unauthenticated')
    invite_response = accept(client)
    assert 'ionoscope_session=' in invite_response.headers['set-cookie']
    client.cookies.clear()
    response = client.post(f'{AUTH}/login', json={'email': EMAIL.upper(), 'password': PASSWORD})
    assert response.status_code == 200
    assert response.json() == {'email': EMAIL}
    cookie = SimpleCookie(response.headers['set-cookie'])['ionoscope_session']
    assert (cookie['path'], cookie['samesite'], cookie['max-age']) == ('/', 'lax', str(30 * 24 * 60 * 60))
    assert cookie['httponly']
    assert bool(cookie['secure']) is secure
    token = cookie.value
    assert len(base64.urlsafe_b64decode(token + '=')) == 32
    with sqlite3.connect(auth_db) as db:
        assert db.execute('SELECT token_hash FROM sessions WHERE token_hash = ?',
                          (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        assert db.execute('SELECT password_hash FROM users WHERE email = ?', (EMAIL,)).fetchone()[0].startswith('$argon2')
    assert token.encode() not in auth_db.read_bytes()
    assert client.get(f'{AUTH}/me').json() == {'email': EMAIL}
    check = client.get(f'{AUTH}/check')
    assert check.status_code == 204
    assert not check.content

    response = client.post(f'{AUTH}/logout')
    assert response.status_code == 204
    assert SimpleCookie(response.headers['set-cookie'])['ionoscope_session']['max-age'] == '0'
    assert client.get(f'{AUTH}/check', headers={'Cookie': f'ionoscope_session={token}'}).status_code == 401
    assert client.post(f'{AUTH}/logout').status_code == 204


def test_session_expires_on_server(auth_db, monkeypatch):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    from app import auth_store
    now = auth_store.time()
    monkeypatch.setattr(auth_store, 'time', lambda: now + 30 * 24 * 60 * 60)
    assert client.get(f'{AUTH}/check').status_code == 401


def test_cli_disable_and_invalid_credentials(auth_db):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    assert EMAIL in cli('list')
    wrong = client.post(f'{AUTH}/login', json={'email': EMAIL, 'password': 'wrong'})
    check_error(wrong, 401, 'invalid_credentials')
    unknown = client.post(f'{AUTH}/login', json={'email': 'unknown@example.com', 'password': PASSWORD})
    assert unknown.status_code == 401
    assert wrong.json() == unknown.json()

    pending = invite()
    cli('disable', EMAIL.upper())
    assert 'disabled' in cli('list')
    assert client.get(f'{AUTH}/check').status_code == 401
    check_error(client.get(f'{AUTH}/invite/{pending}'), 404, 'invite_invalid')
    disabled = client.post(f'{AUTH}/login', json={'email': EMAIL, 'password': PASSWORD})
    assert disabled.status_code == 401
    assert disabled.json() == wrong.json()


def test_cli_reset_revokes_session_and_replaces_password(auth_db):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    pending = invite()
    token = invite(command='reset')
    assert client.get(f'{AUTH}/check').status_code == 401
    check_error(client.get(f'{AUTH}/invite/{pending}'), 404, 'invite_invalid')
    check_error(client.post(f'{AUTH}/login', json={'email': EMAIL, 'password': PASSWORD}),
                401, 'invalid_credentials')
    new_password = PASSWORD + ' changed'
    assert client.post(f'{AUTH}/invite/{token}', json={'password': new_password}).status_code == 200
    assert client.post(f'{AUTH}/login', json={'email': EMAIL, 'password': new_password}).status_code == 200


@pytest.mark.parametrize('limit_by', ['email', 'address'])
def test_login_rate_limit_and_window(auth_db, monkeypatch, limit_by):
    async def login(email, address):
        transport = httpx.ASGITransport(app=app, client=(address, 1234))
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            return await client.post(f'{AUTH}/login', json={'email': email, 'password': 'wrong'})

    for attempt in range(9):
        email = EMAIL if limit_by == 'email' else f'{attempt}@example.com'
        address = f'192.0.2.{attempt + 1}' if limit_by == 'email' else '192.0.2.1'
        response = asyncio.run(login(email, address))
        if attempt < 8:
            check_error(response, 401, 'invalid_credentials')
        else:
            check_error(response, 429, 'too_many_attempts')

    from app import auth_store
    now = auth_store.time()
    monkeypatch.setattr(auth_store, 'time', lambda: now + 15 * 60)
    check_error(asyncio.run(login(email, address)), 401, 'invalid_credentials')


@pytest.mark.parametrize('resource,first,second', [
    ('presets', {'name': 'Task', 'role': 'hf_operator', 'profile': {'allowed_channels_mhz': [5]}},
     {'name': 'Other task', 'role': 'geodesist', 'profile': {'gnss_mode': 'RTK'}}),
    ('places', {'name': 'Home', 'latitude': -90, 'longitude': 180, 'note': None},
     {'name': 'Base', 'latitude': 90, 'longitude': -180, 'note': 'Crew base'}),
])
def test_saved_resources_are_private(auth_db, resource, first, second):
    path = f'{ME}/{resource}'
    owner = TestClient(app, base_url=BASE_URL)
    other = TestClient(app, base_url=BASE_URL)
    check_error(owner.get(path), 401, 'unauthenticated')
    check_error(owner.post(path, json=first), 401, 'unauthenticated')
    accept(owner)
    accept(other, 'second@example.com')
    response = owner.post(path, json=first)
    assert response.status_code == 201
    item = response.json()
    assert item == {**first, 'id': item['id']}
    item_path = f"{path}/{item['id']}"
    assert other.get(path).json() == []
    assert other.post(path, json=second).status_code == 201
    check_error(other.put(item_path, json=second), 404, 'not_found')
    check_error(other.delete(item_path), 404, 'not_found')
    assert owner.get(path).json() == [item]
    response = owner.put(item_path, json=second)
    assert response.status_code == 200
    assert response.json() == {**second, 'id': item['id']}
    assert owner.delete(item_path).status_code == 204
    assert owner.get(path).json() == []
    assert len(other.get(path).json()) == 1


@pytest.mark.parametrize('role,valid,invalid', [
    ('hf_operator', {'allowed_channels_mhz': [5]}, {'allowed_channels_mhz': [31]}),
    ('geodesist', {'gnss_mode': 'PPP'}, {'gnss_mode': 'unknown'}),
    ('drone_pilot', {'latitude': 55, 'longitude': 37}, {'latitude': 55}),
    ('aviation_emergency', {'session_time': '2026-12-07T10:00:00Z'}, {'session_time': '2026-12-07T10:00:00'}),
])
def test_presets_use_the_explanation_profile_schema(auth_db, role, valid, invalid):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    path = f'{ME}/presets'
    response = client.post(path, json={'name': 'Task', 'role': role, 'profile': valid})
    assert response.status_code == 201
    check_error(client.put(f"{path}/{response.json()['id']}",
                           json={'name': 'Task', 'role': role, 'profile': invalid}), 422, 'invalid_request')
    check_error(client.post(path, json={'name': 'Task', 'role': 'unknown', 'profile': valid}),
                422, 'invalid_request')


def test_places_validate_coordinates_and_allow_missing_note(auth_db):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    path = f'{ME}/places'
    response = client.post(path, json={'name': 'Site', 'latitude': 0, 'longitude': 0})
    assert response.status_code == 201
    assert response.json()['note'] is None
    for latitude, longitude in [(91, 0), (-91, 0), (0, 181), (0, -181)]:
        check_error(client.post(path, json={'name': 'Site', 'latitude': latitude, 'longitude': longitude}),
                    422, 'invalid_request')


def test_defaults_are_private_and_replaceable(auth_db):
    owner = TestClient(app, base_url=BASE_URL)
    other = TestClient(app, base_url=BASE_URL)
    path = f'{ME}/defaults'
    empty = {'role': None, 'stations': []}
    check_error(owner.get(path), 401, 'unauthenticated')
    check_error(owner.put(path, json=empty), 401, 'unauthenticated')
    accept(owner)
    accept(other, 'second@example.com')
    assert owner.get(path).json() == empty
    selected = {'role': 'aviation_emergency', 'stations': ['TR169', 'DB049']}
    assert owner.put(path, json=selected).status_code == 200
    assert owner.get(path).json() == selected
    assert other.get(path).json() == empty
    assert owner.put(path, json=empty).json() == empty
    assert owner.get(path).json() == empty


def test_active_only_station_filter(monkeypatch, tmp_path):
    from app.config import Settings

    async def stations(base_url, path, settings):
        return {'stations': [
            {'code': 'TR169', 'location': 'Tromso', 'country': 'Norway',
             'latitude': 69.6, 'longitude_180': 19.2, 'is_active': True},
            {'code': 'DB049', 'is_active': False, 'active': True},
            {'code': 'NOFLAG'},
            {'code': 'FLAG', 'active': True},
        ]}

    monkeypatch.setattr('app.clients.get_json', stations)
    monkeypatch.setattr('app.main.get_settings', lambda: Settings(forecast_cache_dir=tmp_path))
    client = TestClient(app)
    path = '/api/v1/forecast/stations'
    for query in ('', '?active_only=false'):
        assert [row['code'] for row in client.get(path + query).json()['stations']] == [
            'TR169', 'DB049', 'NOFLAG', 'FLAG']
    response = client.get(path + '?active_only=true')
    assert response.status_code == 200
    rows = response.json()['stations']
    assert [row['code'] for row in rows] == ['TR169', 'FLAG']
    assert all(row['active'] for row in rows)
    assert (rows[0]['name'], rows[0]['country'], rows[0]['lat'], rows[0]['lon']) == ('Tromso', 'Norway', 69.6, 19.2)


def test_auth_error_codes_are_published():
    codes = app.openapi()['components']['schemas']['ErrorDetail']['properties']['code']['enum']
    assert {'unauthenticated', 'invalid_credentials', 'too_many_attempts', 'invite_invalid'} <= set(codes), 'auth error codes are not published in the contract'


@pytest.mark.parametrize('path', [f'{AUTH}/me', f'{ME}/places', f'{ME}/presets', f'{ME}/defaults'])
def test_account_responses_are_not_cached(auth_db, path):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    assert client.get(path).headers.get('cache-control') == 'no-store', 'account data may be cached'


def test_auth_database_allows_concurrent_readers(auth_db):
    accept(TestClient(app, base_url=BASE_URL))
    with sqlite3.connect(auth_db) as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal', 'auth database does not use write-ahead logging'
