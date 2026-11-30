"""Input sufficiency and allowed checks; no unvalidated flight/frequency decisions."""
from datetime import datetime
from typing import Literal, Annotated
from pydantic import BaseModel, ConfigDict, Field, AwareDatetime, model_validator


class TaskProfile(BaseModel):
    model_config=ConfigDict(extra='forbid',allow_inf_nan=False)
    communication_mode: Literal['nvis','long_distance'] | None = None
    allowed_channels_mhz: list[Annotated[float,Field(ge=1.6,le=30)]] = Field(default_factory=list,max_length=100)
    gnss_mode: Literal['RTK','PPP','static','standalone'] | None = None
    base_length_km: float | None = Field(default=None,ge=0,le=20040)
    receiver_frequencies: int | None = Field(default=None,ge=1,le=5)
    required_accuracy_m: float | None = Field(default=None,gt=0,le=10000)
    solution: Literal['FIX','FLOAT','NO_FIX','unknown'] | None = None
    satellites: int | None = Field(default=None,ge=0,le=200)
    location: str | None = Field(default=None,max_length=160)
    route: str | None = Field(default=None,max_length=200)
    session_time: AwareDatetime | None = None
    latitude: float | None = Field(default=None,ge=-90,le=90)
    longitude: float | None = Field(default=None,ge=-180,le=180)
    rx_latitude: float | None = Field(default=None,ge=-90,le=90)
    rx_longitude: float | None = Field(default=None,ge=-180,le=180)
    power_w: float | None = Field(default=None,ge=1,le=1_000_000)
    tx_antenna: Literal['isotropic'] | None = None
    rx_antenna: Literal['isotropic'] | None = None
    tx_gain_dbi: float | None = Field(default=None,ge=-30,le=60)
    rx_gain_dbi: float | None = Field(default=None,ge=-30,le=60)
    bandwidth_hz: float | None = Field(default=None,ge=1,le=1_000_000)
    required_snr_db: float | None = Field(default=None,ge=-30,le=200)
    smoothed_ssn: int | None = Field(default=None,ge=1,le=311)
    noise_environment: Literal['CITY','RESIDENTIAL','RURAL','QUIETRURAL','QUIET','NOISY'] | None = None
    modulation: Literal['ANALOG','DIGITAL'] | None = None
    required_reliability_percent: int | None = Field(default=None,ge=1,le=99)
    required_sir_db: float | None = Field(default=None,ge=-30,le=200)
    digital_amplitude_ratio_db: float | None = Field(default=None,ge=0,le=50)
    digital_time_window_ms: float | None = Field(default=None,ge=0,le=50)
    digital_frequency_window_hz: float | None = Field(default=None,ge=0,le=1000)
    digital_required_time_spread_ms: float | None = Field(default=None,ge=0,le=1000)
    digital_required_frequency_spread_hz: float | None = Field(default=None,ge=0,le=1000)
    @model_validator(mode='after')
    def coordinate_pairs(self):
        if (self.latitude is None)!=(self.longitude is None) or (self.rx_latitude is None)!=(self.rx_longitude is None):
            raise ValueError('Both coordinates required')
        return self


def enrich_role_context(context, profile):
    role=context['role']
    # Defaults describe an illustrative task, never measured receiver telemetry.
    defaults = {
        'hf_operator': {'communication_mode': 'nvis'},
        'geodesist': {'gnss_mode': 'RTK', 'required_accuracy_m': 0.05},
        'drone_pilot': {'gnss_mode': 'standalone', 'required_accuracy_m': 5.0},
        'aviation_emergency': {},
    }[role]
    assumed = {key: value for key, value in defaults.items() if getattr(profile, key) is None}
    profile = profile.model_copy(update=assumed)
    context['assumed_profile_fields'] = list(assumed)
    missing=[]
    weather=context.get('space_weather',{})
    metrics=weather.get('metrics',{})
    def available(key): return metrics.get(key,{}).get('status')=='current'
    for key,label in [('kp','Актуальный планетарный Kp'),('tec','Региональный модельный TEC'),('roti','Измеренный региональный ROTI')]:
        if not available(key): missing.append(label)
    if available('tec') and metrics['tec'].get('quality_flag')==0:
        missing.append('Наблюдательное покрытие TEC: выбранная ячейка опирается на фоновую модель')
    if profile.latitude is None:
        missing.append('Координаты самой задачи: региональные данные станции не доказывают применимость к месту работ')
    if context.get('reference_median_mhz') is None:
        missing.append('Согласованная медиана foF2 за тридцать суток')
    if context.get('trend_delta_mhz') is None and not (context.get('forecast_outlook') or context.get('hf_outlook')):
        missing.append('Сопоставимые соседние интервалы для оценки изменения')
    if not profile.location and profile.latitude is None:
        missing.append('Местоположение задачи и применимость станции к нему')
    if role=='hf_operator':
        if not profile.allowed_channels_mhz:
            missing.append('Список разрешённых радиоканалов')
        if not profile.communication_mode:
            missing.append('Режим связи: NVIS или дальняя трасса')
        if not profile.session_time:
            missing.append('Время сеанса связи')
        for key,label in [('drap','Поглощение D-области: актуальный D-RAP для выбранной точки'),('xray','Рентгеновский поток GOES'),('protons','Поток протонов GOES')]:
            if not available(key): missing.append(label)
        if metrics.get('drap',{}).get('warnings'):
            missing.append('Предупреждения источника D-RAP: качество входных данных ограничено')
        missing.append('Проверенные эксплуатационные правила выбора канала; D-RAP не является LUF трассы')
        if profile.communication_mode=='long_distance':
            missing += context.get('path_calculation',{}).get('missing_inputs',[])
            if context.get('path_calculation',{}).get('status')!='available':
                missing.append('Доступный расчёт P.533 для условий сеанса')
        actions=['collect_propagation_data'] if profile.allowed_channels_mhz else ['provide_channel_list']
    elif role=='aviation_emergency':
        if not any(a.get('status')=='current' for a in weather.get('advisories',[])):
            missing.append('Действующее advisory: в доступных публикациях текущий бюллетень не подтверждён; проверьте официальный брифинг')
        missing.append('Проверка применимости advisory ко всему маршруту и эксплуатационные процедуры')
        missing.append('Измеренные индексы сцинтилляций S4/σφ; ROTI не заменяет их')
        if not available('drap'): missing.append('Региональные данные поглощения D-RAP')
        if not profile.route:
            missing.append('Маршрут и эксплуатационный контекст')
        actions=['consult_official_advisory']
    else:
        if not profile.gnss_mode: missing.append('Режим GNSS: RTK, PPP, статика или автономный')
        if profile.required_accuracy_m is None: missing.append('Требуемая точность результата')
        if not profile.solution or profile.solution=='unknown': missing.append('Телеметрия приёмника: тип решения')
        if profile.receiver_frequencies is None: missing.append('Число используемых частот приёмника')
        if profile.gnss_mode=='RTK' and profile.base_length_km is None: missing.append('Длина базы RTK')
        if role=='drone_pilot' and profile.satellites is None: missing.append('Число спутников и показатели качества GNSS')
        actions=(['inspect_receiver_solution'] if profile.solution in ('FLOAT','NO_FIX')
                 else ['verify_control_point'] if role=='geodesist' and profile.solution=='FIX'
                 else ['collect_navigation_context'])
    if context.get('forecast_outlook') or context.get('hf_outlook'):
        actions=['review_forecast_window']
    if context['data_status']!='current':
        actions=['obtain_fresh_data']
        missing.insert(0,'Актуальные измерения/расчёт для текущей работы')
    context.update(profile=profile.model_dump(mode='json'),missing_inputs=missing,allowed_actions=actions)
    return context
