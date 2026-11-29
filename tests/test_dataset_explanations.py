import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import httpx
from fastapi.testclient import TestClient
from app.config import Settings
from app.observations import ObservationHistory, ObservationPoint
from app.dataset_explanations import DatasetExplainRequest, explain_dataset
from app.main import app


def test_historical_observations_use_server_values_and_cache(monkeypatch,tmp_path):
    measured=datetime.now(UTC)-timedelta(days=2)
    async def observations(station,start,end,settings):
        return ObservationHistory(station=station,start=start,end=end,observed=[ObservationPoint(t=measured,value=5.2)])
    calls=[]
    async def post(self,url,**kwargs):
        calls.append(kwargs['json'])
        return httpx.Response(200,request=httpx.Request('POST',url),json={
            'meaning':'Архивные измерения слоя ионосферы.', 'source':'deepseek','provider':'polza','model':'test'})
    monkeypatch.setattr('app.dataset_explanations.read_observations',observations)
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    settings=replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path)
    request=DatasetExplainRequest(station='TR169',role='geodesist',kind='observations')
    first=asyncio.run(explain_dataset(request,settings))
    second=asyncio.run(explain_dataset(request,settings))
    assert first == second
    assert len(calls)==1
    assert calls[0]['last_value_mhz']==5.2
    assert calls[0]['data_status']=='historical'


def test_browser_cannot_supply_measurements():
    response=TestClient(app).post('/api/v1/explain/dataset',json={
        'station':'TR169','role':'geodesist','kind':'observations','last_value_mhz':99})
    assert response.status_code==422


def test_historical_card_uses_saved_observations_not_current_data(monkeypatch,tmp_path):
    from types import SimpleNamespace
    measured=datetime.now(UTC)-timedelta(days=2)
    saved=SimpleNamespace(station='TR169',series=SimpleNamespace(observed=[ObservationPoint(t=measured,value=4.2)]))
    monkeypatch.setattr('app.forecast_cache.load_forecast_by_id',lambda *args: saved)
    async def post(self,url,**kwargs):
        assert kwargs['json']['last_value_mhz']==4.2
        assert kwargs['json']['data_status']=='historical'
        return httpx.Response(200,request=httpx.Request('POST',url),json={'meaning':'Сохранённые наблюдения.', 'source':'template'})
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    result=asyncio.run(explain_dataset(DatasetExplainRequest(station='TR169',role='geodesist',kind='observations',
        forecast_id='TR169_'+'a'*32), replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path)))
    assert result['context']['sample_count']==1


def test_unavailable_weekly_is_explained_without_fake_prediction(monkeypatch,tmp_path):
    from app.clients import UpstreamServiceError
    async def unavailable(*args):
        raise UpstreamServiceError('not ready')
    async def post(self,url,**kwargs):
        assert kwargs['json']['sample_count']==0
        assert kwargs['json']['data_status']=='unavailable'
        return httpx.Response(200,request=httpx.Request('POST',url),json={'meaning':'Недостаточно данных.', 'source':'template'})
    monkeypatch.setattr('app.dataset_explanations.get_json',unavailable)
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    result=asyncio.run(explain_dataset(DatasetExplainRequest(station='TR169',role='drone_pilot',kind='weekly'),
        replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path)))
    assert result['source']=='template'
    assert not list(tmp_path.rglob('*.json'))


def test_reference_matches_utc_slot_and_trend_uses_adjacent_measurements(monkeypatch,tmp_path):
    end=datetime.now(UTC).replace(minute=0,second=0,microsecond=0)-timedelta(minutes=15)
    async def observations(station,start,stop,settings):
        points=[ObservationPoint(t=end-timedelta(days=day),value=4) for day in range(1,26)]
        points += [ObservationPoint(t=end-timedelta(days=day,minutes=15),value=9) for day in range(1,26)]
        points += [ObservationPoint(t=end-timedelta(minutes=15),value=4.8),ObservationPoint(t=end,value=5)]
        return ObservationHistory(station=station,start=start,end=stop,observed=sorted(points,key=lambda p:p.t))
    async def post(self,url,**kwargs):
        context=kwargs['json']
        assert context['reference_median_mhz']==4
        assert context['reference_samples']==25
        assert context['deviation_percent']==25
        assert context['trend_delta_mhz']==0.2
        return httpx.Response(200,request=httpx.Request('POST',url),json={'meaning':'Проверка данных.', 'source':'template'})
    monkeypatch.setattr('app.dataset_explanations.read_observations',observations)
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    asyncio.run(explain_dataset(DatasetExplainRequest(station='TR169',role='geodesist',kind='observations'),
        replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path)))
