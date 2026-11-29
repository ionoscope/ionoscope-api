"""Translate a saved forecast to the internal LLM contract, never browser values."""
import httpx
from pydantic import BaseModel, Field
from typing import Literal


class Action(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    reason: str = Field(default='', max_length=2000)
    verification: str = Field(default='', max_length=2000)


class Explanation(BaseModel):
    forecast_id: str
    source: Literal['deepseek', 'template']
    provider: Literal['polza', 'deepseek'] | None = None
    model: str | None = None
    meaning: str = Field(min_length=1, max_length=2000)
    actions: list[Action] = Field(max_length=20)
    limitations: list[str] = Field(max_length=30)


async def explain_saved_forecast(forecast, role, settings):
    payload = {'forecast': {
        'forecast_id': forecast.forecast_id, 'station': forecast.station,
        'parameter': forecast.parameter, 'prediction': forecast.prediction, 'unit': forecast.unit,
        'forecast_time': forecast.forecast_timestamp.isoformat(), 'freshness': forecast.freshness_status,
    }, 'role': role.value, 'quality': {'issued_at': forecast.generated_at.isoformat(),
        'observation_time': forecast.observation_timestamp.isoformat() if forecast.observation_timestamp else None}}
    async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
        response = await client.post(settings.llm_service_url + '/v1/explain', json=payload)
        response.raise_for_status()
    result = Explanation.model_validate(response.json())
    if result.forecast_id != forecast.forecast_id:
        raise ValueError('Explanation forecast mismatch')
    lines = [result.meaning, '', 'Что сделать:']
    for action in result.actions:
        lines.append(action.text)
        if action.reason:
            lines.append('Почему: ' + action.reason)
        if action.verification:
            lines.append('Как проверить: ' + action.verification)
    lines += ['', 'Ограничения:', *result.limitations, '',
        ('Источник пояснения: DeepSeek через ' + (result.provider or 'API')
         if result.source == 'deepseek' else 'Источник пояснения: правила IonoScope; ответ модели не использован.')]
    return {'text': '\n'.join(lines), 'model': result.model or 'ionoscope-rules-v1',
            'source': result.source, 'provider': result.provider}
