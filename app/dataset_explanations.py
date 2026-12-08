"""Server-owned summaries for observation, archive and weekly explanations."""
import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field, ConfigDict
from typing import Literal

from .llm_adapter import post_explanation
from .llm_keys import LLMKeyRequest
from .clients import get_json, utc_timestamp, UpstreamServiceError
from .observations import read_observations
from .archive import read_archive
from .explanations import save_cache
from .schemas import Role
from .role_context import TaskProfile, enrich_role_context
from statistics import median


class DatasetExplainRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    station: str = Field(pattern=r'^[A-Z0-9_-]{1,32}$')
    role: Role
    kind: Literal['observations','archive','weekly','forecast']
    forecast_id: str | None = Field(default=None, pattern=r'^[A-Z0-9_-]+_[0-9a-f]{32}$', max_length=128)
    profile: TaskProfile = Field(default_factory=TaskProfile)


class DatasetResult(BaseModel):
    meaning: str = Field(min_length=1, max_length=2000)
    source: Literal['deepseek','template']
    provider: Literal['polza','deepseek'] | None = None
    model: str | None = None
    fallback_reason: str | None = None
    advice: dict | None = None


def hf_window(windows, session_time, now):
    future = sorted(window for window in windows if window[0] < window[1] and window[1] > now)
    if session_time is not None and session_time < now:
        return {'selection': 'past_session'}
    if session_time is None:
        selected = next(iter(future), None)
    else:
        selected = next((w for w in future if w[0] <= session_time < w[1]), None)
    if selected is None:
        return {'selection': 'no_matching_interval'}
    start, end, value = selected
    return {'selection': 'session' if session_time is not None else 'next_interval',
            'target_start': start.isoformat(), 'target_end': end.isoformat(), 'predicted_mhz': value}


async def explain_dataset(request, settings, override: LLMKeyRequest | None = None):
    station = request.station.upper()
    now = datetime.now(UTC)
    context = dict(station=station, role=request.role.value, kind=request.kind,
                   data_status='unavailable', sample_count=0)
    values, times = [], []
    if request.kind == 'forecast':
        from .forecast_cache import load_forecast_by_id, ForecastCacheMiss
        if not request.forecast_id:
            raise ValueError('Forecast ID required')
        try:
            forecast = load_forecast_by_id(request.forecast_id, settings)
        except ForecastCacheMiss:
            forecast = None
        if forecast and forecast.forecast_timestamp:
            if forecast.station != station:
                raise ValueError('Forecast station mismatch')
            values = [forecast.prediction]
            times = [forecast.forecast_timestamp]
            context['generated_at'] = forecast.generated_at.isoformat()
            context['data_status'] = 'historical' if forecast.forecast_timestamp<=now else 'current'
            if times[0] > now:
                from .forecast_cache import evaluate_forecast
                if evaluate_forecast(forecast, settings, now=now).status != 'fresh':
                    context['data_status'] = 'stale'
                start = forecast.forecast_interval_start
                if start is not None and start < times[0]:
                    context['forecast_outlook'] = hf_window(
                        [(start, times[0], forecast.prediction)], request.profile.session_time, now
                    )
                    source = next((p for p in forecast.series.observed
                                   if p.t == forecast.source_timestamp and p.value is not None
                                   and 0 < p.value <= 100), None)
                    observed = forecast.observation_timestamp
                    if (source and forecast.current_fof2_available and observed
                            and source.t <= observed < start and observed <= forecast.generated_at):
                        context['forecast_outlook'].update(observed_interval_mhz=source.value,
                            observed_at=observed.isoformat(),
                            minutes_before_target_end=round((times[0]-observed).total_seconds()/60, 2))
                        if 'predicted_mhz' in context['forecast_outlook']:
                            context['forecast_outlook']['forecast_minus_observed_mhz'] = round(
                                forecast.prediction - source.value, 3)
    elif request.kind == 'observations':
        if request.forecast_id:
            from .forecast_cache import load_forecast_by_id, ForecastCacheMiss
            try:
                saved = load_forecast_by_id(request.forecast_id, settings)
            except ForecastCacheMiss:
                saved = None
            if saved and saved.station != station:
                raise ValueError('Observation station mismatch')
            points = [p for p in saved.series.observed if p.value is not None] if saved else []
            values, times = [p.value for p in points], [p.t for p in points]
        else:
            end = now.replace(minute=now.minute//15*15, second=0, microsecond=0)-timedelta(minutes=15)
            history = await read_observations(station,end-timedelta(days=30),end,settings)
            reference_points=[p for p in history.observed if p.value is not None]
            points = [p for p in reference_points if p.t>=end-timedelta(days=7)]
            values = [p.value for p in points]
            times = [p.observation_timestamp or p.t for p in points]
        if points and len(points) >= 2 and points[-1].t-points[-2].t == timedelta(minutes=15):
            context.update(trend_delta_mhz=round(points[-1].value-points[-2].value,3),trend_kind='observed_step')
        context['data_status'] = 'current' if times and now-max(times)<timedelta(minutes=30) else 'historical'
    elif request.kind == 'archive':
        history = await read_archive(station,now-timedelta(days=30),now,500,settings)
        points = [p for p in history.items if p.source=='api' and p.forecast_timestamp]
        values = [p.prediction for p in points]
        times = [p.forecast_timestamp for p in points]
        context['data_status'] = 'historical'
    else:
        try:
            weekly = await get_json(settings.ml_service_url,f'/api/v1/weekly/{station}',settings)
        except (UpstreamServiceError,httpx.HTTPError):
            weekly = {'station':station,'points':[]}
        if weekly.get('station') != station:
            raise ValueError('Weekly station mismatch')
        context['generated_at'] = weekly.get('generated_at')
        context['coverage_percent'] = weekly.get('input_coverage_percent')
        points = weekly.get('points',[])
        values = [p['prediction'] for p in points]
        times = [utc_timestamp(p['target_end']) for p in points]
        context['data_status'] = 'stale' if weekly.get('worker_stale') or weekly.get('forecast_stale') else 'current'
        if times:
            windows = [(utc_timestamp(p['target_start']), end, value)
                       for p, end, value in zip(points, times, values) if p.get('target_start')]
            if max(times) <= now:
                context['data_status'] = 'historical'
            else:
                context['forecast_outlook'] = hf_window(windows, request.profile.session_time, now)
    if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or not 0<v<=100 for v in values):
        raise ValueError('Invalid dataset values')
    context['sample_count'] = len(values)
    if values:
        if request.kind == 'observations':
            context['observed_period_median_mhz'] = median(values)
        context.update(minimum_mhz=min(values),maximum_mhz=max(values),
                       last_value_mhz=values[times.index(max(times))],
                       period_start=min(times).isoformat(),period_end=max(times).isoformat())
    else:
        context['data_status'] = 'unavailable'
    if values and request.kind != 'weekly':
        target = max(times)
        slot = target.replace(minute=target.minute//15*15, second=0, microsecond=0)
        if request.kind == 'forecast' and context.get('forecast_outlook'):
            slot = forecast.forecast_interval_start
        start = slot - timedelta(days=30)
        history_end = slot - timedelta(days=1) if context.get('forecast_outlook') else slot
        if request.kind == 'observations' and not request.forecast_id and history.start <= start:
            background_points = history.observed
        else:
            try:
                background_points = (await read_observations(station,start,history_end,settings)).observed
            except (UpstreamServiceError,httpx.HTTPError):
                background_points = []
        if request.kind == 'observations' and context.get('trend_delta_mhz') is None:
            previous_slot = slot - timedelta(minutes=15)
            previous = next((p.value for p in background_points if p.t == previous_slot
                             and p.value is not None and 0 < p.value <= 100), None)
            if previous is not None:
                context.update(trend_kind='observed_step',
                    trend_delta_mhz=round(context['last_value_mhz'] - previous, 3))
        daily = {p.t.date(): p.value for p in background_points
                 if start <= p.t < slot and p.value is not None and 0 < p.value <= 100
                 and (not context.get('forecast_outlook') or (
                     p.observation_timestamp is not None
                     and p.t <= p.observation_timestamp <= min(now, forecast.generated_at)))
                 and (p.t.hour,p.t.minute) == (slot.hour,slot.minute)}
        context['reference_samples'] = len(daily)
        if len(daily) >= 20:
            reference = median(daily.values())
            context.update(reference_median_mhz=reference,
                deviation_percent=round(100*(context['last_value_mhz']/reference-1),2))
    if request.kind == 'weekly' and context.get('forecast_outlook', {}).get('predicted_mhz') is not None:
        # Only measurements available by issue time may explain a forecast.
        outlook = context['forecast_outlook']
        cutoff = min(now, utc_timestamp(weekly['generated_at'])) if weekly.get('generated_at') else None
        if cutoff is not None:
            target = utc_timestamp(outlook['target_start'])
            slot = target.replace(minute=target.minute//15*15, second=0, microsecond=0)
            end = cutoff.replace(minute=cutoff.minute//15*15, second=0, microsecond=0)
            start = end - timedelta(days=30)
            try:
                history = (await read_observations(station, start, end, settings)).observed
            except (UpstreamServiceError, httpx.HTTPError):
                history = []
            usable = [p for p in history if p.value is not None and 0 < p.value <= 100
                      and start <= p.t <= end and p.observation_timestamp is not None
                      and p.t <= p.observation_timestamp <= cutoff
                      and p.observation_timestamp < target]
            if usable:
                latest = max(usable, key=lambda p: p.observation_timestamp)
                outlook.update(observed_interval_mhz=latest.value,
                    observed_at=latest.observation_timestamp.isoformat(),
                    minutes_before_target_end=round((utc_timestamp(outlook['target_end'])
                        - latest.observation_timestamp).total_seconds()/60, 2),
                    forecast_minus_observed_mhz=round(outlook['predicted_mhz']-latest.value, 3))
            daily = {p.t.date(): p.value for p in usable
                     if start < p.t < slot and (p.t.hour, p.t.minute) == (slot.hour, slot.minute)}
            context['reference_samples'] = len(daily)
            if len(daily) >= 20:
                reference = median(daily.values())
                context.update(reference_median_mhz=reference,
                    deviation_percent=round(100*(outlook['predicted_mhz']/reference-1), 2))
    if settings.space_weather_enabled:
        from .space_weather import collect_space_weather
        latitude,longitude=request.profile.latitude,request.profile.longitude
        basis='task'
        if latitude is None:
            try:
                detail=await get_json(settings.data_api_url,f'/api/v1/stations/{station}',settings)
                latitude,longitude=detail.get('latitude'),detail.get('longitude_180')
                if longitude is None: longitude=detail.get('longitude')
                if latitude is not None: latitude=float(latitude)
                if longitude is not None: longitude=(float(longitude)+180)%360-180
                if latitude is None or longitude is None or not -90<=float(latitude)<=90: latitude=longitude=None
                basis='station'
            except (httpx.HTTPError,UpstreamServiceError,ValueError,TypeError): latitude=longitude=None
        context['space_weather']=await collect_space_weather(latitude,longitude,now=now)
        context['space_weather']['coordinate_basis']=basis
        context['space_weather']['timing_relation']='current_monitoring_only_not_historical_reconstruction_or_weekly_prediction'
        # Preserve timing after exact timestamps are removed from the LLM prompt.
        for item in context['space_weather'].get('metrics', {}).values():
            if item.get('status') not in ('current', 'stale') or not item.get('observed_at'):
                continue
            measured = utc_timestamp(item['observed_at'])
            item['age_minutes'] = round(max(0, (now-measured).total_seconds()/60), 2)
            target_end = context.get('forecast_outlook', {}).get('target_end')
            if target_end:
                item['minutes_before_target_end'] = round(
                    (utc_timestamp(target_end)-measured).total_seconds()/60, 2)
    if request.role.value=='hf_operator' and request.profile.communication_mode=='long_distance':
        from .propagation import calculate_path
        context['path_calculation']=await calculate_path(request.profile,settings)
    # Preserve the existing HF card contract while sharing forecast facts across roles.
    if request.role == Role.hf_operator and context.get('forecast_outlook'):
        context['hf_outlook'] = context['forecast_outlook']
    context=enrich_role_context(context,request.profile)
    def stable(value):
        if isinstance(value,dict): return {k:stable(v) for k,v in value.items() if k not in ('as_of','fetched_at','age_minutes')}
        if isinstance(value,list): return [stable(v) for v in value]
        return value
    context['as_of'] = now.isoformat()
    path = None
    if override is None:
        key = hashlib.sha256(json.dumps(stable(context),sort_keys=True).encode()).hexdigest()
        path = settings.forecast_cache_dir/'role-explanations-v11'/f'{key}.json'
        try:
            cached = json.loads(path.read_text(encoding='utf-8'))
            if now.timestamp()-path.stat().st_mtime < 21600:
                if settings.space_weather_enabled:
                    cached['context']=context
                return cached
        except (OSError,ValueError):
            pass
    if not settings.llm_service_url:
        raise HTTPException(503,detail={'code':'explanation_unavailable','message':'Explanation service not configured'})
    result = DatasetResult.model_validate(
        await post_explanation('/explain-dataset', context, settings, override)).model_dump()
    result.update(station=station,kind=request.kind,context=context)
    if path is not None and result['source']=='deepseek':
        save_cache(path,result)
    return result
