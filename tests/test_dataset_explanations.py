import pytest
import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import httpx
from fastapi.testclient import TestClient
from app.config import Settings
from app.observations import ObservationHistory, ObservationPoint
from app.dataset_explanations import DatasetExplainRequest, explain_dataset
from app.main import app
from app.dataset_explanations import hf_window


def test_hf_windows_handle_boundaries_gaps_and_no_session():
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    step = timedelta(minutes=15)
    windows = [(now-step, now, 9), (now, now+step, 5), (now+step, now+2*step, 6)]
    assert hf_window(windows, None, now)['predicted_mhz'] == 5
    assert hf_window(windows, now+step, now)['predicted_mhz'] == 6
    assert hf_window(windows, now+2*step, now) == {'selection':'no_matching_interval'}
    assert hf_window(windows, now-step, now) == {'selection':'past_session'}


@pytest.mark.parametrize('role',['hf_operator','geodesist','drone_pilot','aviation_emergency'])
def test_hf_weekly_picks_session_instead_of_last_point(role,monkeypatch,tmp_path):
    start = datetime.now(UTC) + timedelta(days=1)
    step = timedelta(minutes=15)
    points = [dict(target_start=(start+i*step).isoformat(), target_end=(start+(i+1)*step).isoformat(),
                   prediction=value) for i,value in enumerate((4.0, 5.4, 7.0))]
    async def weekly(*args):
        return dict(station='TR169',points=points,worker_stale=False,forecast_stale=False)
    async def post(self,url,**kwargs):
        c = kwargs['json']
        assert c['forecast_outlook']['selection'] == 'session'
        assert c['forecast_outlook']['predicted_mhz'] == 5.4
        assert c['last_value_mhz'] == 7
        return httpx.Response(200,request=httpx.Request('POST',url),json={'meaning':'Проверка.', 'source':'template'})
    monkeypatch.setattr('app.dataset_explanations.get_json',weekly)
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    asyncio.run(explain_dataset(DatasetExplainRequest(station='TR169',role=role,kind='weekly',
        profile={'session_time':start+step}),replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path)))


@pytest.mark.parametrize('role',['hf_operator','geodesist','drone_pilot','aviation_emergency'])
def test_hf_forecast_keeps_source_measurement_and_prediction_distinct(role,monkeypatch,tmp_path):
    from app.schemas import ForecastResponse
    from app.examples import FORECAST_EXAMPLE
    now = datetime.now(UTC)
    step = timedelta(minutes=15)
    slot = now.replace(minute=now.minute//15*15,second=0,microsecond=0)
    source = slot-step
    observed = slot-timedelta(minutes=1)
    forecast = ForecastResponse.model_validate(dict(FORECAST_EXAMPLE,station='TR169',
        source_timestamp=source,source_interval_end=slot,observation_timestamp=observed,
        current_fof2_available=True,forecast_interval_start=slot,forecast_timestamp=slot+step,
        generated_at=now,prediction=5.4,series={'observed':[{'t':source,'value':5.1}]}))
    monkeypatch.setattr('app.forecast_cache.load_forecast_by_id',lambda *args: forecast)
    async def history(station,start,end,settings):
        assert end == slot-timedelta(days=1)
        return ObservationHistory(station=station,start=start,end=end,observed=[])
    monkeypatch.setattr('app.dataset_explanations.read_observations',history)
    async def post(self,url,**kwargs):
        c = kwargs['json']
        assert c['allowed_actions'] == ['review_forecast_window']
        assert 'Сопоставимые соседние интервалы для оценки изменения' not in c['missing_inputs']
        assert c['forecast_outlook'] == dict(selection='next_interval',target_start=slot.isoformat(),
            target_end=(slot+step).isoformat(), predicted_mhz=5.4, observed_interval_mhz=5.1,
            observed_at=observed.isoformat(), minutes_before_target_end=16, forecast_minus_observed_mhz=0.3)
        assert 'trend_delta_mhz' not in c
        return httpx.Response(200,request=httpx.Request('POST',url),json={'meaning':'Проверка.', 'source':'template'})
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    asyncio.run(explain_dataset(DatasetExplainRequest(station='TR169',role=role,kind='forecast',
        forecast_id='TR169_'+'a'*32),replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path)))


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


@pytest.mark.parametrize('role',['hf_operator','geodesist','drone_pilot','aviation_emergency'])
def test_weekly_uses_only_observations_before_issue(role,monkeypatch, tmp_path):
    issued = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)-timedelta(days=1)
    target = issued+timedelta(days=3)
    async def weekly(*args):
        return dict(station='TR169', generated_at=issued.isoformat(), points=[
            dict(target_start=target.isoformat(), target_end=(target+timedelta(minutes=15)).isoformat(), prediction=5)])
    async def observations(station, start, end, settings):
        assert end == issued
        points = [ObservationPoint(t=issued-timedelta(days=d), value=4,
            observation_timestamp=issued-timedelta(days=d)+timedelta(minutes=1)) for d in range(1, 26)]
        points += [ObservationPoint(t=issued-timedelta(minutes=15), value=4.5,
            observation_timestamp=issued-timedelta(minutes=1)),
            ObservationPoint(t=issued, value=99, observation_timestamp=issued+timedelta(minutes=1))]
        return ObservationHistory(station=station, start=start, end=end, observed=points)
    async def post(self, url, **kwargs):
        c = kwargs['json']
        assert c['forecast_outlook']['observed_interval_mhz'] == 4.5
        assert c['forecast_outlook']['forecast_minus_observed_mhz'] == 0.5
        assert c['forecast_outlook']['minutes_before_target_end'] == 4336
        assert c['reference_samples'] == 25
        assert c['reference_median_mhz'] == 4
        assert c['deviation_percent'] == 25
        assert 'trend_delta_mhz' not in c
        return httpx.Response(200, request=httpx.Request('POST', url), json={'meaning':'Проверка.', 'source':'template'})
    monkeypatch.setattr('app.dataset_explanations.get_json', weekly)
    monkeypatch.setattr('app.dataset_explanations.read_observations', observations)
    monkeypatch.setattr(httpx.AsyncClient, 'post', post)
    asyncio.run(explain_dataset(DatasetExplainRequest(station='TR169', role=role, kind='weekly',
        profile={'session_time':target}), replace(Settings(), llm_service_url='http://llm', forecast_cache_dir=tmp_path)))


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


@pytest.mark.parametrize('role',['hf_operator','geodesist','drone_pilot','aviation_emergency'])
@pytest.mark.parametrize('scenario',['past_week','stale','missing_interval','history_unavailable'])
def test_weekly_time_limits_for_all_roles(role,scenario,monkeypatch,tmp_path):
    from app.clients import UpstreamServiceError
    now=datetime.now(UTC)
    target=now+timedelta(days=-2 if scenario=='past_week' else 1)
    async def weekly(*args):
        return dict(station='TR169',generated_at=now.isoformat(),forecast_stale=scenario=='stale',
            points=[dict(target_start=target.isoformat(),
                target_end=(target+timedelta(minutes=15)).isoformat(),prediction=5.4)])
    async def history(*args):
        raise UpstreamServiceError('History unavailable')
    async def post(self,url,**kwargs):
        c=kwargs['json']
        if scenario=='past_week':
            assert c['data_status']=='historical'
            assert c['allowed_actions']==['obtain_fresh_data']
        else:
            outlook=c['forecast_outlook']
            if scenario=='missing_interval':
                assert outlook=={'selection':'no_matching_interval'}
            else:
                assert outlook['predicted_mhz']==5.4
                assert 'observed_interval_mhz' not in outlook
            assert c['allowed_actions']==(['obtain_fresh_data'] if scenario=='stale'
                                           else ['review_forecast_window'])
        assert c.get('reference_median_mhz') is None
        return httpx.Response(200,request=httpx.Request('POST',url),json={'meaning':'Проверка.', 'source':'template'})
    monkeypatch.setattr('app.dataset_explanations.get_json',weekly)
    monkeypatch.setattr('app.dataset_explanations.read_observations',history)
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    asyncio.run(explain_dataset(DatasetExplainRequest(station='TR169',role=role,kind='weekly',
        profile={'session_time':target+timedelta(hours=1)} if scenario=='missing_interval' else {}),
        replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path)))


@pytest.mark.parametrize('role',['hf_operator','geodesist','drone_pilot','aviation_emergency'])
def test_monitoring_has_its_own_lag_for_every_role(role,monkeypatch,tmp_path):
    from app.clients import UpstreamServiceError
    now=datetime.now(UTC)
    minute=[0]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return now+timedelta(minutes=minute[0])
    monkeypatch.setattr('app.dataset_explanations.datetime',Clock)
    calls=[]
    target=now+timedelta(days=1)
    async def weekly(*args):
        return dict(station='TR169',generated_at=now.isoformat(),points=[dict(
            target_start=target.isoformat(),target_end=(target+timedelta(minutes=15)).isoformat(),prediction=5.4)])
    async def history(*args):
        raise UpstreamServiceError('No history')
    async def weather(*args,**kwargs):
        return {'metrics':{'kp':{'status':'current','value':2,
            'observed_at':(now-timedelta(hours=1)).isoformat()}}}
    async def post(self,url,**kwargs):
        calls.append(kwargs['json'])
        c=kwargs['json']
        metric=c['space_weather']['metrics']['kp']
        assert metric['value']==2
        assert metric['age_minutes']==pytest.approx(60,abs=0.1)
        assert metric['minutes_before_target_end']==1515
        assert c['space_weather']['timing_relation']=='current_monitoring_only_not_historical_reconstruction_or_weekly_prediction'
        return httpx.Response(200,request=httpx.Request('POST',url),json={'meaning':'Проверка.', 'source':'deepseek'})
    monkeypatch.setattr('app.dataset_explanations.get_json',weekly)
    monkeypatch.setattr('app.dataset_explanations.read_observations',history)
    monkeypatch.setattr('app.space_weather.collect_space_weather',weather)
    monkeypatch.setattr(httpx.AsyncClient,'post',post)
    request=DatasetExplainRequest(station='TR169',role=role,kind='weekly',
        profile={'latitude':55,'longitude':37})
    settings=replace(Settings(),llm_service_url='http://llm',forecast_cache_dir=tmp_path,
        space_weather_enabled=True)
    asyncio.run(explain_dataset(request,settings))
    minute[0]=1
    cached=asyncio.run(explain_dataset(request,settings))
    assert len(calls)==1
    assert cached['context']['space_weather']['metrics']['kp']['age_minutes']==61
