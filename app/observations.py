"""Observation history independent of prediction readiness and ML availability."""
import math
from datetime import timedelta
from urllib.parse import urlencode

from .clients import get_json, utc_timestamp, UpstreamServiceError
from .schemas import APIModel, ObservedPoint, UTCDateTime


class ObservationPoint(ObservedPoint):
    observation_timestamp: UTCDateTime | None = None


class ObservationHistory(APIModel):
    station: str
    start: UTCDateTime
    end: UTCDateTime
    unit: str = "MHz"
    step_minutes: int = 15
    observed: list[ObservationPoint]


async def read_observations(station, start, end, settings):
    query = urlencode({"start": start.isoformat(), "end": end.isoformat(),
                       "allow_partial": "true", "include_inactive": "true"})
    payload = await get_json(settings.data_api_url, f"/api/v1/features/{station}?{query}", settings)
    if payload.get("station") != station or not isinstance(payload.get("records"), list):
        raise UpstreamServiceError("Invalid observation history")
    points = {}
    for row in payload["records"]:
        if row.get("station") != station:
            raise UpstreamServiceError("Observation station mismatch")
        t = utc_timestamp(row["timestamp"])
        value = row.get("features", {}).get("foF2")
        observed = utc_timestamp(row["observation_timestamp"]) if row.get("observation_timestamp") else None
        if (start <= t <= end and row.get("current_fof2_available") is True and observed
                and t <= observed < t + timedelta(minutes=15)
                and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)):
            points[t] = (value, observed)
    # Explicit gaps prevent connecting separate observation runs.
    observed = []
    t = start
    while t <= end:
        value, measured = points.get(t, (None, None))
        observed.append(ObservationPoint(t=t, value=value, observation_timestamp=measured))
        t += timedelta(minutes=15)
    return ObservationHistory(station=station, start=start, end=end, observed=observed)
