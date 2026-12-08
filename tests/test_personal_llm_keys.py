import os

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.auth_store import connect, issue_invite
from app.main import app


URL = "/api/v1/me/llm-key"
DATASET = "/api/v1/explain/dataset"
CONTEXT = {"station": "TR169", "role": "geodesist", "kind": "observations"}
KEY = "example-personal-key-abcd"
BODY = {"provider": "polza", "api_key": KEY}
UNCONFIGURED = {"available": True, "configured": False, "provider": None, "last4": None, "readable": True}
CONFIGURED = {"available": True, "configured": True, "provider": "polza", "last4": "abcd", "readable": True}


@pytest.fixture
def account_db(monkeypatch, tmp_path):
    path = tmp_path / "users.db"
    monkeypatch.setenv("IONOSCOPE_AUTH_DB_PATH", str(path))
    monkeypatch.setenv("IONOSCOPE_FORECAST_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("IONOSCOPE_KEY_SECRET", Fernet.generate_key().decode())
    monkeypatch.setenv("IONOSCOPE_LLM_SERVICE_URL", "http://llm:8003")
    monkeypatch.setenv("IONOSCOPE_SPACE_WEATHER_ENABLED", "false")
    return path


def signed_in(path, email="first@example.com"):
    client = TestClient(app, base_url="https://example.com")
    token = issue_invite(path, email)
    client.post(f"/api/v1/auth/invite/{token}", json={"password": "a test password"})
    return client


def test_the_database_stores_ciphertext_that_decrypts_to_the_trimmed_key(account_db):
    client = signed_in(account_db)
    client.put(URL, json={**BODY, "api_key": f"  {KEY}  "})
    with connect(account_db) as db:
        ciphertext = db.execute("SELECT ciphertext FROM user_llm_keys").fetchone()[0]
    decrypted = Fernet(os.environ["IONOSCOPE_KEY_SECRET"]).decrypt(ciphertext)
    assert (KEY.encode() in ciphertext, decrypted) == (False, KEY.encode())


def test_the_save_and_status_responses_expose_only_key_metadata(account_db):
    client = signed_in(account_db)
    assert [client.put(URL, json=BODY).json(), client.get(URL).json()] == [CONFIGURED, CONFIGURED]


def test_deleting_a_personal_key_restores_unconfigured_status(account_db):
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    assert (client.delete(URL).status_code, client.get(URL).json()) == (204, UNCONFIGURED)


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_key_endpoints_require_a_session(account_db, method):
    params = {"json": BODY} if method == "PUT" else {}
    assert TestClient(app).request(method, URL, **params).status_code == 401


@pytest.mark.parametrize("secret", ["", "invalid"])
def test_unavailable_encryption_disables_saving_and_hides_key_status(account_db, monkeypatch, secret):
    client = signed_in(account_db)
    monkeypatch.setenv("IONOSCOPE_KEY_SECRET", secret)
    response = client.put(URL, json=BODY)
    assert (response.status_code, response.json()["detail"]["code"], client.get(URL).json()) == (
        503, "personal_keys_unavailable", {**UNCONFIGURED, "available": False},
    )


@pytest.mark.parametrize("key", ["", "abcd", "word space", "тестовый", "x" * 513])
def test_invalid_keys_are_rejected_without_echoing_the_input(account_db, key):
    response = signed_in(account_db).put(URL, json={**BODY, "api_key": key})
    assert (response.status_code, response.json()) == (
        422, {"detail": {"code": "invalid_request", "message": "Request validation failed"}},
    )


@pytest.fixture
def provider(monkeypatch):
    from app.observations import ObservationHistory

    calls = []
    replies = []

    async def observations(station, start, end, settings):
        return ObservationHistory(station=station, start=start, end=end, observed=[])

    async def post(self, url, **kwargs):
        calls.append((httpx.URL(url).path, dict(httpx.Headers(kwargs.get("headers")))))
        status, body = replies.pop(0) if replies else (200, {
            "meaning": "Объяснение", "source": "deepseek", "provider": "polza", "model": "test",
        })
        return httpx.Response(status, request=httpx.Request("POST", url), json=body)

    monkeypatch.setattr("app.dataset_explanations.read_observations", observations)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return calls, replies


def test_a_personal_request_bypasses_shared_cache_and_only_uses_its_own_key(account_db, provider):
    calls, _ = provider
    owner = signed_in(account_db)
    other = signed_in(account_db, "second@example.com")
    owner.put(URL, json=BODY)
    other.post(DATASET, json=CONTEXT, headers={"X-IonoScope-LLM-Key": "ignored-browser-key"})
    owner.post(DATASET, json=CONTEXT)
    assert calls == [
        ("/v1/explain-dataset", {}),
        ("/v1/personal/explain-dataset", {"x-ionoscope-llm-provider": "polza", "x-ionoscope-llm-key": KEY}),
    ]


def test_a_provider_rejection_becomes_an_http_424_without_a_server_key_retry(account_db, provider):
    calls, replies = provider
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    replies.append((424, {"detail": {"code": "override_key_rejected", "message": KEY}}))
    response = client.post(DATASET, json=CONTEXT)
    assert (response.status_code, response.json()["detail"], len(calls)) == (
        424, {"code": "personal_llm_key_rejected",
              "message": "Провайдер отклонил ваш личный ключ, проверьте его в «Настройках»"}, 1,
    )


def test_a_saved_key_that_cannot_be_decrypted_does_not_use_the_server_key(account_db, provider, monkeypatch):
    calls, _ = provider
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    monkeypatch.setenv("IONOSCOPE_KEY_SECRET", Fernet.generate_key().decode())
    response = client.post(DATASET, json=CONTEXT)
    assert (response.status_code, response.json()["detail"]["code"], calls) == (503, "personal_keys_unavailable", [])


def test_streaming_explanation_rejection_is_reported_before_sse_starts(account_db, provider, monkeypatch):
    from types import SimpleNamespace

    from app.examples import FORECAST_EXAMPLE
    from app.schemas import ForecastResponse

    forecast = ForecastResponse.model_validate(FORECAST_EXAMPLE)
    monkeypatch.setattr("app.main.load_forecast_by_id", lambda *args: forecast)
    monkeypatch.setattr("app.main.evaluate_forecast", lambda *args: SimpleNamespace(is_usable=True, freshness_status="fresh"))
    monkeypatch.setattr("app.main.with_freshness", lambda result, status: result)
    calls, replies = provider
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    replies.append((424, {"detail": {"code": "override_key_rejected"}}))
    response = client.post("/api/v1/explain", json={"forecast_id": forecast.forecast_id})
    assert (response.status_code, response.json()["detail"]["code"], calls) == (
        424, "personal_llm_key_rejected",
        [("/v1/personal/explain", {"x-ionoscope-llm-provider": "polza", "x-ionoscope-llm-key": KEY})],
    )


def test_an_older_llm_service_cannot_receive_a_server_key_retry(account_db, provider):
    calls, replies = provider
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    replies.append((404, {"detail": "Not Found"}))
    response = client.post(DATASET, json=CONTEXT)
    assert (response.status_code, [path for path, _ in calls]) == (503, ["/v1/personal/explain-dataset"])


def test_a_personal_result_is_not_written_to_the_shared_cache(account_db, provider, tmp_path):
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    result = client.post(DATASET, json=CONTEXT)
    assert (result.status_code, list((tmp_path / "cache").rglob("*.json"))) == (200, [])


def test_status_reports_a_key_that_no_longer_decrypts_as_unreadable(account_db, monkeypatch):
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    monkeypatch.setenv("IONOSCOPE_KEY_SECRET", Fernet.generate_key().decode())
    assert client.get(URL).json() == {**CONFIGURED, "readable": False}


def test_keys_shorter_than_twenty_characters_are_rejected(account_db):
    response = signed_in(account_db).put(URL, json={**BODY, "api_key": "TR169-short-key"})
    assert response.status_code == 422


@pytest.mark.parametrize("status", [401, 402, 403])
def test_a_raw_provider_rejection_is_reported_as_a_rejected_personal_key(account_db, provider, status):
    _, replies = provider
    client = signed_in(account_db)
    client.put(URL, json=BODY)
    replies.append((status, {"detail": "Unauthorized"}))
    assert client.post(DATASET, json=CONTEXT).json()["detail"]["code"] == "personal_llm_key_rejected"
