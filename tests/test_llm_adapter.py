import asyncio
from dataclasses import replace
import httpx
import pytest
from app.config import Settings
from app.schemas import ForecastResponse, Role
from app.examples import FORECAST_EXAMPLE
from app.llm_adapter import explain_saved_forecast
from app.explanations import explain_stream


def test_saved_forecast_to_structured_service_and_sse(monkeypatch, tmp_path):
    forecast = ForecastResponse.model_validate(FORECAST_EXAMPLE)
    settings = replace(Settings(), llm_service_url='http://llm:8003', forecast_cache_dir=tmp_path)
    async def post(self, url, **kwargs):
        payload = kwargs['json']
        assert url == 'http://llm:8003/v1/explain'
        assert payload['forecast']['prediction'] == forecast.prediction
        assert payload['role'] == 'geodesist'
        return httpx.Response(200, request=httpx.Request('POST',url), json={
            'forecast_id':forecast.forecast_id, 'source':'template', 'meaning':'Пояснение foF2',
            'actions':[{'text':'Проверьте качество решения.'}], 'limitations':['Недостаточно данных.']})
    monkeypatch.setattr(httpx.AsyncClient, 'post', post)
    async def collect():
        return [event async for event in explain_stream(forecast, Role.geodesist, settings)]
    events = asyncio.run(collect())
    assert 'event: done' in events[-1]
    assert 'ionoscope-rules-v1' in events[-1]
    assert not list(tmp_path.rglob('*.json'))


def test_wrong_forecast_response_is_rejected(monkeypatch):
    async def post(self, url, **kwargs):
        return httpx.Response(200, request=httpx.Request('POST',url), json={
            'forecast_id':'wrong', 'source':'template', 'meaning':'Текст', 'actions':[], 'limitations':[]})
    monkeypatch.setattr(httpx.AsyncClient, 'post', post)
    with pytest.raises(ValueError):
        asyncio.run(explain_saved_forecast(ForecastResponse.model_validate(FORECAST_EXAMPLE), Role.geodesist,
            replace(Settings(), llm_service_url='http://llm:8003')))
