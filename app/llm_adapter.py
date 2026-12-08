"""Translate a saved forecast to the internal LLM contract, never browser values."""
import json

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field
from typing import Literal

from .config import Settings
from .llm_keys import LLMKeyRequest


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


async def post_explanation(path: str, payload: dict, settings: Settings,
                           override: LLMKeyRequest | None) -> dict:
    prefix = "/v1/personal" if override else "/v1"
    headers = {}
    if override:
        key = override.api_key.get_secret_value()
        headers = {"X-IonoScope-LLM-Provider": override.provider, "X-IonoScope-LLM-Key": key}
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
            response = await client.post(settings.llm_service_url + prefix + path, json=payload, headers=headers)
        if override and response.status_code in (401, 402, 403, 424):
            data = response.json() if response.status_code == 424 else {}
            detail = data.get("detail") if isinstance(data, dict) else None
            if response.status_code != 424 or (
                    isinstance(detail, dict) and detail.get("code") == "override_key_rejected"):
                raise HTTPException(424, detail={
                    "code": "personal_llm_key_rejected",
                    "message": "Провайдер отклонил ваш личный ключ, проверьте его в «Настройках»",
                })
        response.raise_for_status()
        data = response.json()
        if override and json.dumps(key)[1:-1] in json.dumps(data):
            raise ValueError("Explanation service returned a credential")
        return data
    except (httpx.HTTPError, ValueError):
        if not override:
            raise
        raise ValueError("Personal explanation request failed") from None


async def explain_saved_forecast(forecast, role, settings, override: LLMKeyRequest | None = None):
    payload = {'forecast': {
        'forecast_id': forecast.forecast_id, 'station': forecast.station,
        'parameter': forecast.parameter, 'prediction': forecast.prediction, 'unit': forecast.unit,
        'forecast_time': forecast.forecast_timestamp.isoformat(), 'freshness': forecast.freshness_status,
    }, 'role': role.value, 'quality': {'issued_at': forecast.generated_at.isoformat(),
        'observation_time': forecast.observation_timestamp.isoformat() if forecast.observation_timestamp else None}}
    result = Explanation.model_validate(await post_explanation('/explain', payload, settings, override))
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
