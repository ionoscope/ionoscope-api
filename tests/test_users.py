"""Exercise account administration and the API's session and ownership boundaries."""

import asyncio
import base64
import hashlib
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from http.cookies import SimpleCookie
from threading import Barrier
from time import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app


AUTH = '/api/v1/auth'
ME = '/api/v1/me'
ADMIN = '/api/v1/admin/users'
SECOND_EMAIL = 'second@example.com'
EMAIL = 'first@example.com'
PASSWORD = 'a long test password'
BASE_URL = 'https://example.com'
VERSION_ONE_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT,
    disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
    expires_at REAL NOT NULL,
    used_at REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS login_failures (
    email TEXT NOT NULL,
    address TEXT NOT NULL,
    failed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS login_failures_email ON login_failures(email, failed_at);
CREATE INDEX IF NOT EXISTS login_failures_address ON login_failures(address, failed_at);
CREATE INDEX IF NOT EXISTS login_failures_time ON login_failures(failed_at);
CREATE TABLE IF NOT EXISTS saved_items (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK(kind IN ('presets', 'places')),
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS saved_items_owner ON saved_items(user_id, kind);
CREATE TABLE IF NOT EXISTS user_defaults (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    payload TEXT NOT NULL
);
PRAGMA user_version = 1;
COMMIT;
"""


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
    assert client.get(f'{AUTH}/me').json() == {'email': EMAIL, 'is_admin': False}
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
    assert client.get(f'{AUTH}/me').json() == {'email': EMAIL, 'is_admin': False}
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
    assert {'unauthenticated', 'invalid_credentials', 'too_many_attempts', 'invite_invalid', 'forbidden', 'conflict'} <= set(codes), 'auth error codes are not published in the contract'


@pytest.mark.parametrize('path', [f'{AUTH}/me', f'{ME}/places', f'{ME}/presets', f'{ME}/defaults'])
def test_account_responses_are_not_cached(auth_db, path):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    assert client.get(path).headers.get('cache-control') == 'no-store', 'account data may be cached'


def test_auth_database_allows_concurrent_readers(auth_db):
    accept(TestClient(app, base_url=BASE_URL))
    with sqlite3.connect(auth_db) as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal', 'auth database does not use write-ahead logging'


def test_migrate_version_one_auth_db(auth_db):
    auth_db.parent.mkdir()
    expires_at = time() + 3600
    session_hash = hashlib.sha256(b'old-session').hexdigest()
    invite_hash = hashlib.sha256(b'old-invite').hexdigest()
    rows = {
        'users': [(1, EMAIL, '$legacy-hash', 0), (2, SECOND_EMAIL, None, 1)],
        'sessions': [(session_hash, 1, expires_at)],
        'invites': [(invite_hash, 2, expires_at, None)],
        'login_failures': [(EMAIL, '192.0.2.1', time())],
        'saved_items': [('saved-id', 1, 'places', '{"name":"Home","latitude":0,"longitude":0}')],
        'user_defaults': [(1, '{"role":"geodesist","stations":["TR169"]}')],
    }
    with closing(sqlite3.connect(auth_db)) as db, db:
        db.executescript(VERSION_ONE_SCHEMA)
        for table, values in rows.items():
            placeholders = ', '.join('?' for _ in values[0])
            db.executemany(f'INSERT INTO {table} VALUES ({placeholders})', values)
        assert db.execute('PRAGMA user_version').fetchone()[0] == 1

    client = TestClient(app, base_url=BASE_URL, cookies={'ionoscope_session': 'old-session'})
    response = client.get(f'{AUTH}/me')
    assert response.status_code == 200
    with closing(sqlite3.connect(auth_db)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 3
        assert db.execute('SELECT id, email, password_hash, disabled FROM users ORDER BY id').fetchall() == rows['users']
        assert db.execute('SELECT DISTINCT is_admin FROM users').fetchall() == [(0,)]
        for table in rows.keys() - {'users'}:
            assert db.execute(f'SELECT * FROM {table}').fetchall() == rows[table]
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    assert response.json() == {'email': EMAIL, 'is_admin': False}
    assert client.get(f'{AUTH}/invite/old-invite').json() == {'email': SECOND_EMAIL}
    assert client.get(f'{ME}/places').json()[0]['name'] == 'Home'
    assert client.get(f'{ME}/defaults').json() == {'role': 'geodesist', 'stations': ['TR169']}


def test_concurrent_first_requests_migrate_version_one_once(auth_db):
    auth_db.parent.mkdir()
    with closing(sqlite3.connect(auth_db)) as db, db:
        db.executescript(VERSION_ONE_SCHEMA)
        db.execute('INSERT INTO users (email) VALUES (?)', (EMAIL,))

    from app import auth_store
    ready = Barrier(8)

    def first_access(_):
        ready.wait()
        with auth_store.connect(auth_db) as db:
            return tuple(db.execute('SELECT email, is_admin, created_at FROM users').fetchone())

    with ThreadPoolExecutor(8) as pool:
        migrated = list(pool.map(first_access, range(8)))
    assert migrated == [migrated[0]] * 8
    assert migrated[0][:2] == (EMAIL, 0)


@pytest.mark.parametrize('method,path,body', [
    ('GET', ADMIN, None),
    ('POST', ADMIN, {'email': SECOND_EMAIL, 'is_admin': False}),
    ('POST', f'{ADMIN}/{SECOND_EMAIL}/reset', None),
    ('POST', f'{ADMIN}/{SECOND_EMAIL}/disable', None),
    ('PUT', f'{ADMIN}/{SECOND_EMAIL}/admin', {'is_admin': True}),
])
def test_admin_endpoints_require_admin_session(auth_db, method, path, body):
    client = TestClient(app, base_url=BASE_URL)
    check_error(client.request(method, path, json=body), 401, 'unauthenticated')
    accept(client)
    check_error(client.request(method, path, json=body), 403, 'forbidden')


@pytest.fixture
def admin_client(auth_db):
    client = TestClient(app, base_url=BASE_URL)
    accept(client)
    cli('admin', EMAIL.upper())
    return client


def test_admin_invite_list_and_reinvite(admin_client):
    assert admin_client.get(f'{AUTH}/me').json() == {'email': EMAIL, 'is_admin': True}
    body = {'email': f' {SECOND_EMAIL.upper()} ', 'is_admin': False}
    response = admin_client.post(ADMIN, json=body)
    assert response.status_code == 201
    url = response.json()['invite_url']
    assert url.startswith(BASE_URL + '/invite/')
    assert response.json() == {'email': SECOND_EMAIL, 'invite_url': url}
    old_token = url.rsplit('/', 1)[1]

    first_list = admin_client.get(ADMIN)
    assert first_list.status_code == 200
    users = first_list.json()
    assert users == [
        {'email': EMAIL, 'is_admin': True, 'status': 'active', 'created_at': users[0]['created_at']},
        {'email': SECOND_EMAIL, 'is_admin': False, 'status': 'invited', 'created_at': users[1]['created_at']},
    ]
    for user in users:
        assert datetime.fromisoformat(user['created_at']).utcoffset().total_seconds() == 0

    response = admin_client.post(ADMIN, json={**body, 'is_admin': True},
                                 headers={'X-Forwarded-Proto': 'http', 'Host': 'public.example.com:8080', 'X-Forwarded-Host': 'attacker.example'})
    assert response.status_code == 201
    url = response.json()['invite_url']
    assert url.startswith('http://public.example.com:8080/invite/')
    token = url.rsplit('/', 1)[1]
    check_error(admin_client.get(f'{AUTH}/invite/{old_token}'), 404, 'invite_invalid')
    other = TestClient(app, base_url=BASE_URL)
    assert other.post(f'{AUTH}/invite/{token}', json={'password': PASSWORD}).status_code == 200
    assert other.get(f'{AUTH}/me').json() == {'email': SECOND_EMAIL, 'is_admin': True}
    assert admin_client.get(ADMIN).json()[1] == {**users[1], 'is_admin': True, 'status': 'active'}


def test_admin_reset_and_disable_revoke_sessions(admin_client):
    other = TestClient(app, base_url=BASE_URL)
    accept(other, SECOND_EMAIL)
    old_invite = invite(SECOND_EMAIL)
    response = admin_client.post(f'{ADMIN}/{SECOND_EMAIL}/reset',
                                 headers={'X-Forwarded-Proto': 'http', 'Host': 'public.example.com'})
    assert response.status_code == 200
    url = response.json()['invite_url']
    assert response.json() == {'email': SECOND_EMAIL, 'invite_url': url}
    assert url.startswith('http://public.example.com/invite/')
    check_error(other.get(f'{AUTH}/me'), 401, 'unauthenticated')
    check_error(other.get(f'{AUTH}/invite/{old_invite}'), 404, 'invite_invalid')
    check_error(other.post(f'{AUTH}/login', json={'email': SECOND_EMAIL, 'password': PASSWORD}),
                401, 'invalid_credentials')
    assert admin_client.get(ADMIN).json()[1]['status'] == 'invited'
    token = url.rsplit('/', 1)[1]
    assert other.post(f'{AUTH}/invite/{token}', json={'password': PASSWORD}).status_code == 200

    outstanding_invite = invite(SECOND_EMAIL)
    response = admin_client.post(f'{ADMIN}/{SECOND_EMAIL}/disable')
    assert response.status_code == 204
    assert not response.content
    assert admin_client.get(ADMIN).json()[1]['status'] == 'disabled'
    check_error(other.get(f'{AUTH}/me'), 401, 'unauthenticated')
    check_error(other.get(f'{AUTH}/invite/{outstanding_invite}'), 404, 'invite_invalid')


def test_admin_can_grant_and_revoke_another_users_role(admin_client):
    other = TestClient(app, base_url=BASE_URL)
    accept(other, SECOND_EMAIL)
    path = f'{ADMIN}/{SECOND_EMAIL}/admin'
    for role in (True, False):
        assert admin_client.put(path, json={'is_admin': role}).status_code == 200
        assert other.get(f'{AUTH}/me').json() == {'email': SECOND_EMAIL, 'is_admin': role}
    check_error(other.get(ADMIN), 403, 'forbidden')


def test_admin_cannot_disable_or_demote_self_with_another_active_admin(admin_client):
    other = TestClient(app, base_url=BASE_URL)
    accept(other, SECOND_EMAIL)
    cli('admin', SECOND_EMAIL)
    check_error(admin_client.post(f'{ADMIN}/{EMAIL.upper()}/disable'), 409, 'conflict')
    check_error(admin_client.put(f'{ADMIN}/{EMAIL}/admin', json={'is_admin': False}), 409, 'conflict')
    check_error(admin_client.post(ADMIN, json={'email': EMAIL, 'is_admin': False}), 409, 'conflict')
    assert admin_client.get(f'{AUTH}/me').json() == {'email': EMAIL, 'is_admin': True}


def test_last_active_admin_is_protected_even_with_an_invited_admin(admin_client):
    cli('invite', SECOND_EMAIL, '--base-url', BASE_URL, '--admin')
    check_error(admin_client.post(f'{ADMIN}/{EMAIL}/disable'), 409, 'conflict')
    check_error(admin_client.put(f'{ADMIN}/{EMAIL}/admin', json={'is_admin': False}), 409, 'conflict')
    check_error(admin_client.post(f'{ADMIN}/{EMAIL}/reset'), 409, 'conflict')
    for command in (('disable', EMAIL), ('admin', EMAIL, '--revoke'), ('reset', EMAIL, '--base-url', BASE_URL)):
        result = subprocess.run([sys.executable, '-m', 'app.users', *command],
                                capture_output=True, text=True)
        assert result.returncode == 2
        assert 'last active admin' in result.stderr
    assert admin_client.get(f'{AUTH}/me').json() == {'email': EMAIL, 'is_admin': True}


def test_cli_admin_flags_and_role_listing(admin_client):
    url = cli('invite', SECOND_EMAIL, '--base-url', BASE_URL + '/', '--admin')
    assert url.startswith(BASE_URL + '/invite/')
    assert f'{EMAIL}\tactive\tadmin' in cli('list').splitlines()
    assert f'{SECOND_EMAIL}\tpending\tadmin' in cli('list').splitlines()
    other = TestClient(app, base_url=BASE_URL)
    token = url.rsplit('/', 1)[1]
    assert other.post(f'{AUTH}/invite/{token}', json={'password': PASSWORD}).status_code == 200
    assert other.get(f'{AUTH}/me').json() == {'email': SECOND_EMAIL, 'is_admin': True}
    cli('admin', SECOND_EMAIL.upper(), '--revoke')
    assert f'{SECOND_EMAIL}\tactive\tuser' in cli('list').splitlines()
    assert other.get(f'{AUTH}/me').json() == {'email': SECOND_EMAIL, 'is_admin': False}
    cli('admin', SECOND_EMAIL)
    assert f'{SECOND_EMAIL}\tactive\tadmin' in cli('list').splitlines()
    assert other.get(f'{AUTH}/me').json() == {'email': SECOND_EMAIL, 'is_admin': True}


def test_admin_invite_link_uses_the_configured_public_address(admin_client, monkeypatch):
    monkeypatch.setenv('IONOSCOPE_PUBLIC_URL', 'https://iono.example/')
    response = admin_client.post(ADMIN, json={'email': SECOND_EMAIL, 'is_admin': False},
                                 headers={'Host': 'attacker.example', 'X-Forwarded-Host': 'attacker.example'})
    assert response.json()['invite_url'].startswith('https://iono.example/invite/'), 'invite link follows request headers'


def test_change_own_password(auth_db):
    with TestClient(app, base_url=BASE_URL) as first, TestClient(app, base_url=BASE_URL) as second:
        accept(first)
        accept(second, SECOND_EMAIL)
        old_session = first.cookies.get('ionoscope_session')
        payload = {'current_password': PASSWORD, 'new_password': 'another long password'}
        assert first.post(f'{AUTH}/password', json={**payload, 'email': SECOND_EMAIL}).status_code == 422
        assert first.post(f'{AUTH}/password', json={**payload, 'current_password': 'wrong'}).status_code == 400
        assert first.post(f'{AUTH}/password', json={**payload, 'new_password': 'short'}).status_code == 422
        assert first.post(f'{AUTH}/password', json=payload).status_code == 204
        assert first.get(f'{AUTH}/me').status_code == 200
        assert first.get(f'{AUTH}/me', headers={'cookie': f'ionoscope_session={old_session}'}).status_code == 401
        assert second.get(f'{AUTH}/me').status_code == 200
        assert second.post(f'{AUTH}/login', json={'email': SECOND_EMAIL, 'password': PASSWORD}).status_code == 200
        assert first.post(f'{AUTH}/login', json={'email': EMAIL, 'password': PASSWORD}).status_code == 401
        assert first.post(f'{AUTH}/login', json={'email': EMAIL, 'password': payload['new_password']}).status_code == 200
    with TestClient(app, base_url=BASE_URL) as anonymous:
        assert anonymous.post(f'{AUTH}/password', json=payload).status_code == 401
