"""Public source adapters. Every value retains time, spatial scope and provenance."""
import asyncio
import json
import math
import re
import time
from datetime import UTC, datetime, timedelta
from weakref import WeakValueDictionary

import httpx

SWPC='https://services.swpc.noaa.gov'
URLS={
    'kp':SWPC+'/products/noaa-planetary-k-index.json',
    'xray':SWPC+'/json/goes/primary/xrays-1-day.json',
    'protons':SWPC+'/json/goes/primary/integral-protons-1-day.json',
    'drap':SWPC+'/text/drap_global_frequencies.txt',
    'tec_index':SWPC+'/products/glotec/geojson_2d_urt.json',
    'roti':'https://data.impc.dlr.de/roti/DLR_GNSS_GCG_L3_ROTI-MEAN_NC_GLOBAL/latest/DLR_GNSS_GCG_L3_ROTI-MEAN_NC_GLOBAL_latest_D.json',
    'advisories':SWPC+'/json/icao-space-weather-advisories.json',
}
_cache={}
_locks=WeakValueDictionary()


def timestamp(value):
    if not isinstance(value,str): raise ValueError('Missing timestamp')
    result=datetime.fromisoformat(value.replace('Z','+00:00'))
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def number(value,lower=0,upper=1e9):
    if isinstance(value,bool): raise ValueError('Boolean measurement')
    result=float(value)
    if not math.isfinite(result) or not lower<=result<=upper: raise ValueError('Invalid measurement')
    return result


def freshness(at,now,max_age):
    age=(now-timestamp(at)).total_seconds()
    return 'current' if -120<=age<=max_age else 'stale' if age>max_age else 'invalid_time'


def metric(key,value,at,now,max_age,unit,scope,kind,**extra):
    return dict(status=freshness(at,now,max_age),value=value,unit=unit,
        observed_at=timestamp(at).isoformat(),source_url=URLS[key],scope=scope,kind=kind,**extra)


def parse_kp(payload,now):
    if payload and isinstance(payload[0],list):
        payload=[dict(zip(payload[0],row)) for row in payload[1:]]
    rows=[]
    for row in payload:
        try:
            at=timestamp(row['time_tag']); value=number(row.get('Kp',row.get('kp_index')),0,9)
            if at<=now+timedelta(minutes=2): rows.append((at,value))
        except (ValueError,TypeError,KeyError): continue
    at,value=max(rows)
    return metric('kp',value,at.isoformat(),now,4*3600,'Kp','planetary','estimated_three_hour_index',
        interval_end=(at+timedelta(hours=3)).isoformat())


def parse_goes(payload,now,key):
    energy='0.1-0.8nm' if key=='xray' else '>=10 MeV'
    rows=[]
    for row in payload:
        try:
            if row.get('energy')!=energy: continue
            if row.get('electron_contaminaton') is True or row.get('electron_contamination') is True: continue
            at=timestamp(row['time_tag']); value=number(row['flux'])
            if at<=now+timedelta(minutes=2): rows.append((at,value))
        except (ValueError,TypeError,KeyError): continue
    at,value=max(rows)
    return metric(key,value,at.isoformat(),now,15*60,'W/m²' if key=='xray' else 'pfu',
        'GOES primary satellite','satellite_flux',energy=energy)


def lon_delta(a,b): return abs((a-b+180)%360-180)


def parse_drap(text,now,latitude,longitude):
    at=re.search(r'Product Valid At\s*:\s*(\d{4}-\d\d-\d\d \d\d:\d\d) UTC',text)[1]
    warnings=[line.split(':',1)[1].strip() for line in text.splitlines()
        if re.match(r'#\s*(X-RAY|Proton) Warning\s*:',line) and line.split(':',1)[1].strip()]
    grid=[]; longitudes=None
    for line in text.splitlines():
        if re.match(r'^\s*-178\s+-174',line): longitudes=[float(v) for v in line.split()]
        if re.match(r'^\s*-?\d+\s*\|',line):
            lat,values=line.split('|',1); values=[number(v,0,100) for v in values.split()]
            if longitudes is None or len(values)!=len(longitudes): raise ValueError('Invalid D-RAP grid')
            grid.append((float(lat),values))
    lat,values=min(grid,key=lambda row:abs(row[0]-latitude))
    col=min(range(len(longitudes)),key=lambda i:lon_delta(longitudes[i],longitude))
    return metric('drap',values[col],at,now,15*60,'MHz','nearest D-RAP grid cell','modeled_haf_1db',
        latitude=lat,longitude=longitudes[col],warnings=warnings,
        limitation='Частота модельного поглощения 1 дБ; это не LUF трассы и не разрешение сменить канал.')


def parse_tec(payload,now,latitude,longitude,url):
    candidates=[]
    for feature in payload['features']:
        if feature['geometry']['type']!='Point': continue
        lon,lat=feature['geometry']['coordinates']
        if abs(lat-latitude)<=1.251 and lon_delta(lon,longitude)<=2.501:
            candidates.append(feature)
    point=min(candidates,key=lambda f:abs(f['geometry']['coordinates'][1]-latitude)+lon_delta(f['geometry']['coordinates'][0],longitude))
    props=point['properties']; value=number(props['tec'],0,1000)
    flag=number(props['quality_flag'],0,5)
    return metric('tec_index',value,payload['time_tag'],now,30*60,'TECU','nearest GloTEC grid cell',
        'assimilative_model',source_product_url=url,latitude=point['geometry']['coordinates'][1],
        longitude=point['geometry']['coordinates'][0],quality_flag=flag,
        limitation='Модель TEC, не ROTI и не ошибка GNSS. При quality_flag=0 ячейка опирается на фоновую модель.')


def parse_roti(payload,now,latitude,longitude):
    meta=payload['metadata']
    at=meta['temporal_coverage']['end_time']
    # Select actual measured links in the requested 2° cell. Empty map cells can
    # contain zero, so reading a zero from the matrix would invent quiet conditions.
    lat0=math.floor((min(latitude,89.999999)+90)/2)*2-90
    lon0=math.floor((((longitude+180)%360))/2)*2-180
    values=[]
    for point in meta['integrated_gnss_stations']['features']:
        lon,lat=point['geometry']['coordinates']; lon=(lon+180)%360-180
        if lat0<=lat<lat0+2 and lon0<=lon<lon0+2:
            try: values.append(number(point['properties']['roti'],0,100))
            except (ValueError,TypeError,KeyError): pass
    if not values:
        return dict(status='no_coverage',source_url=URLS['roti'],observed_at=timestamp(at).isoformat(),
            scope='requested 2 degree cell',limitation='В ячейке нет измеренных GNSS-лучей; нулевой ROTI не подставляется.')
    return metric('roti',round(sum(values)/len(values),6),at,now,20*60,'TECU/min',
        'requested 2 degree cell','measured_link_bin_mean',link_count=len(values),
        latitude=lat0+1,longitude=lon0+1,
        attribution='IMPC, German Aerospace Center (DLR), Neustrelitz',
        license_url='https://impc.dlr.de/about/license-agreement',
        limitation='Среднее по доступным лучам в ячейке, не телеметрия вашего приёмника и не индекс S4.')


def parse_advisory(text,url,now):
    text=text.replace('\r','')
    match=re.search(r'DTG:\s*(\d{8}/\d{4})Z',text)
    if not match: raise ValueError('Missing advisory DTG')
    issued=datetime.strptime(match[1],'%Y%m%d/%H%M').replace(tzinfo=UTC)
    def field(name):
        value=re.search(r'^'+re.escape(name)+r':\s*(.*)$',text,re.M)
        return value[1].strip() if value else None
    status=freshness(issued.isoformat(),now,6*3600)
    next_time=None
    scheduled=re.search(r'(\d{8}/\d{4})Z',field('NXT ADVISORY') or '')
    if scheduled:
        next_time=datetime.strptime(scheduled[1],'%Y%m%d/%H%M').replace(tzinfo=UTC)
        if next_time<=now and status=='current': status='stale'
    if re.search(r'^STATUS:\s*(TEST|EXER)',text,re.M): status='test'
    elif 'NO FURTHER ADVISORIES' in text: status='ended' if status=='current' else 'stale'
    return dict(status=status,issued_at=issued.isoformat(),issuer=field('SWXC'),
        advisory_number=field('ADVISORY NR'),effect=field('SWX EFFECT'),source_url=url,
        applicability='not_assessed',raw=text[:8000],next_advisory_at=next_time.isoformat() if next_time else None,
        limitation='Официальный бюллетень; применимость к маршруту должна проверяться отдельно.')


async def fetch(client,url,ttl=60):
    """Bounded shared cache; no user-controlled network URL or redirects."""
    lock=_locks.setdefault(url,asyncio.Lock())
    async with lock:
        now=time.monotonic()
        if url in _cache and now-_cache[url][0]<ttl: return _cache[url][1]
        async with client.stream('GET',url,timeout=6) as response:
            response.raise_for_status(); chunks=[]; size=0
            async for chunk in response.aiter_bytes():
                size+=len(chunk)
                if size>12_000_000: raise ValueError('Source response too large')
                chunks.append(chunk)
        text=b''.join(chunks).decode('utf-8')
        for cached_url in list(_cache):
            if now-_cache[cached_url][0]>600: _cache.pop(cached_url,None)
        if len(_cache)>=32:
            _cache.pop(min(_cache,key=lambda key:_cache[key][0]),None)
        _cache[url]=(now,text)
        return text


async def collect_space_weather(latitude=None,longitude=None,*,now=None):
    now=now or datetime.now(UTC)
    result=dict(as_of=now.isoformat(),coordinates=None,metrics={},advisories=[],
        advisory_feed=dict(status='unavailable',source_url=URLS['advisories'],
            limitation='Публичный интерфейс NOAA помечен experimental; не заменяет предполётный брифинг/AMHS.'),
        official_advisory_url='https://www.ilmailusaa.fi/warnings.html')
    if latitude is not None and longitude is not None:
        result['coordinates']=dict(latitude=latitude,longitude=longitude)
    async with httpx.AsyncClient(follow_redirects=False,headers={'User-Agent':'IonoScope/0.2 (scientific data integration)'}) as client:
        async def one(key):
            try:
                if key in ('drap','tec','roti') and latitude is None:
                    result['metrics'][key]=dict(status='location_required',source_url=URLS.get(key,URLS['tec_index']))
                    return
                if key=='tec':
                    files=json.loads(await fetch(client,URLS['tec_index'],300))
                    files=[f for f in files if timestamp(f['time_tag'])<=now+timedelta(minutes=2)]
                    latest=max(files,key=lambda f:timestamp(f['time_tag']))
                    path=latest['url']
                    if not re.fullmatch(r'/products/glotec/geojson_2d_urt/glotec_icao_\d{8}T\d{6}Z\.geojson',path):
                        raise ValueError('Unexpected GloTEC path')
                    url=SWPC+path; payload=json.loads(await fetch(client,url,300))
                    if timestamp(payload['time_tag'])!=timestamp(latest['time_tag']): raise ValueError('GloTEC time mismatch')
                    value=parse_tec(payload,now,latitude,longitude,url)
                else:
                    raw=await fetch(client,URLS[key])
                    if key=='kp': value=parse_kp(json.loads(raw),now)
                    elif key in ('xray','protons'): value=parse_goes(json.loads(raw),now,key)
                    elif key=='drap': value=parse_drap(raw,now,latitude,longitude)
                    else: value=parse_roti(json.loads(raw),now,latitude,longitude)
                result['metrics'][key]=value
            except (httpx.HTTPError,ValueError,TypeError,KeyError,IndexError):
                result['metrics'][key]=dict(status='unavailable',source_url=URLS.get(key,URLS['tec_index']))
        async def advisories():
            try:
                payload=json.loads(await fetch(client,URLS['advisories'],600))
                if not isinstance(payload,list): raise ValueError('Invalid advisory feed')
                result['advisory_feed']['status']='empty' if not payload else 'unparsed'
                result['advisory_feed']['fetched_at']=now.isoformat()
                for row in payload[:100]:
                    if isinstance(row,str): raw=row
                    elif isinstance(row,dict): raw=next((row[k] for k in ('raw','raw_text','text','advisory') if isinstance(row.get(k),str)),None)
                    else: raw=None
                    if raw:
                        try:
                            result['advisories'].append(parse_advisory(raw,URLS['advisories'],now))
                            result['advisory_feed']['status']='available'
                        except ValueError: pass
            except (httpx.HTTPError,ValueError,TypeError,KeyError): pass
        async def bulletin(centre,effect):
            url=f'https://tgftp.nws.noaa.gov/data/raw/fn/fnxx0{effect}.{centre.lower()}..txt'
            try:
                raw=await fetch(client,url,600)
                result['advisories'].append(parse_advisory(raw,url,now))
            except (httpx.HTTPError,ValueError,TypeError,KeyError): pass
        await asyncio.gather(*(one(key) for key in ('kp','xray','protons','drap','tec','roti')),
            advisories(),*(bulletin(centre,effect) for centre in ('KWNP','EFKL','LFPW','UUAG') for effect in (1,2)))
    result['advisories'].sort(key=lambda item:(item['issued_at'],item['source_url']),reverse=True)
    return result
