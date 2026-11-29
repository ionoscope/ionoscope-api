"""Isolated official P.533 executable; monthly scenarios, never a live forecast."""
import asyncio
import csv
import math
import os
from datetime import UTC
from pathlib import Path
from tempfile import TemporaryDirectory

REVISION='82017594a1c6cacfaa7e86954c4ae7b3a5825a3d'
REQUIRED={
    'latitude':'Широта передатчика','longitude':'Долгота передатчика',
    'rx_latitude':'Широта приёмника','rx_longitude':'Долгота приёмника',
    'session_time':'Время сеанса с часовым поясом','power_w':'Мощность передатчика, Вт',
    'tx_antenna':'Подтверждённая модель антенны передатчика',
    'rx_antenna':'Подтверждённая модель антенны приёмника',
    'tx_gain_dbi':'Усиление передающей антенны, дБи','rx_gain_dbi':'Усиление приёмной антенны, дБи',
    'bandwidth_hz':'Полоса приёмника, Гц','required_snr_db':'Требуемое отношение сигнал/шум, дБ',
    'smoothed_ssn':'Сглаженное число солнечных пятен R12 для месячного сценария',
    'noise_environment':'Шумовая обстановка','modulation':'Аналоговый или цифровой вид связи',
    'required_reliability_percent':'Требуемая месячная надёжность, %',
}
DIGITAL={
    'required_sir_db':'Требуемое отношение сигнал/помеха, дБ',
    'digital_amplitude_ratio_db':'Допустимое отношение амплитуд, дБ',
    'digital_time_window_ms':'Временное окно цифрового сигнала, мс',
    'digital_frequency_window_hz':'Частотное окно цифрового сигнала, Гц',
    'digital_required_time_spread_ms':'Допустимое временное рассеяние, мс',
    'digital_required_frequency_spread_hz':'Допустимое частотное рассеяние, Гц',
}


def missing_inputs(profile):
    fields={**REQUIRED,**(DIGITAL if profile.modulation=='DIGITAL' else {})}
    missing=[label for name,label in fields.items() if getattr(profile,name) is None]
    if not profile.allowed_channels_mhz: missing.append('Список разрешённых каналов')
    if len(profile.allowed_channels_mhz)>20: missing.append('Не более двадцати каналов в одном расчёте P.533')
    return missing


def configuration(profile,data_dir):
    at=profile.session_time.astimezone(UTC)
    rows={
        'PathName':'"IonoScope monthly scenario"','PathTXName':'"TX"','PathRXName':'"RX"',
        'Path.L_tx.lat':profile.latitude,'Path.L_tx.lng':profile.longitude,
        'Path.L_rx.lat':profile.rx_latitude,'Path.L_rx.lng':profile.rx_longitude,
        'TXAntFilePath':'"ISOTROPIC"','RXAntFilePath':'"ISOTROPIC"',
        'TXGOS':profile.tx_gain_dbi,'RXGOS':profile.rx_gain_dbi,
        'AntennaOrientation':'"TX2RX"','TXBearing':0,'RXBearing':0,
        'Path.year':at.year,'Path.month':at.month,'Path.hour':at.hour+1,
        'Path.SSN':profile.smoothed_ssn,
        'Path.frequency':','.join(f'{f:.6f}' for f in profile.allowed_channels_mhz),
        'Path.txpower':10*math.log10(profile.power_w/1000),
        'Path.BW':profile.bandwidth_hz,'Path.SNRr':profile.required_snr_db,
        'Path.SNRXXp':profile.required_reliability_percent,'Path.Relr':profile.required_reliability_percent,
        'Path.ManMadeNoise':'"'+profile.noise_environment+'"',
        'Path.Modulation':'"'+profile.modulation+'"','Path.SorL':'"SHORTPATH"',
        'RptFilePath':'"./"','RptFileFormat':'= "RPT_BMUF | RPT_SNR | RPT_BCR"',
        'latinc':1,'lnginc':1,'DataFilePath':'"'+str(Path(data_dir).resolve())+'/"',
    }
    if profile.modulation=='DIGITAL':
        rows.update({'Path.SIRr':profile.required_sir_db,'Path.A':profile.digital_amplitude_ratio_db,
            'Path.TW':profile.digital_time_window_ms,'Path.FW':profile.digital_frequency_window_hz,
            'Path.T0':profile.digital_required_time_spread_ms,'Path.F0':profile.digital_required_frequency_spread_hz})
    for corner in ('LL','LR','UL','UR'):
        rows[corner+'.lat']=profile.rx_latitude; rows[corner+'.lng']=profile.rx_longitude
    text='\n'.join(f'{key} {value}' for key,value in rows.items())+'\n'
    if any(len(line)>240 for line in text.splitlines()): raise ValueError('Configuration line too long')
    return text


def parse_report(text,profile):
    lines=text.splitlines()
    start=next(i for i,line in enumerate(lines) if line.strip().startswith('month,hour,frequency'))
    reader=csv.DictReader(lines[start:]); result=[]
    for row in reader:
        if not row.get('frequency') or not row['frequency'].strip(): continue
        try:
            frequency=float(row['frequency']); muf=float(row['BMUF']); snr=float(row['SNR']); bcr=float(row['BCR'])
            month=int(row['month']); hour=int(row['hour'])
        except (KeyError,ValueError,TypeError): raise ValueError('Invalid P.533 report')
        if not all(math.isfinite(v) for v in (frequency,muf,snr,bcr)) or not 0<=bcr<=100 or not 0<=muf<=100:
            raise ValueError('Invalid P.533 output values')
        at=profile.session_time.astimezone(UTC)
        if month!=at.month or hour!=at.hour+1: raise ValueError('P.533 scenario time mismatch')
        index=len(result)
        if index>=len(profile.allowed_channels_mhz) or abs(frequency-profile.allowed_channels_mhz[index])>0.0051:
            raise ValueError('P.533 channel mismatch')
        result.append(dict(frequency_mhz=profile.allowed_channels_mhz[index],reported_frequency_mhz=frequency,
            basic_muf_mhz=muf,snr_db=snr,basic_circuit_reliability_percent=bcr))
    if len(result)!=len(profile.allowed_channels_mhz): raise ValueError('Incomplete P.533 report')
    return result


async def calculate_path(profile,settings):
    result=dict(status='missing_inputs',method='ITU-R P.533-14 / P.372-15',source_revision=REVISION,
        source_url='https://github.com/ITU-R-Study-Group-3/ITU-R-HF',
        missing_inputs=missing_inputs(profile),channels=[],
        limitations=['Месячная статистическая модель для выбранного часа, не прогноз на пятнадцать минут.',
            'Изотропные антенны с заданным усилением — явно заданное приближение, не диаграммы реальных антенн.',
            'Расчёт не учитывает текущую вспышку и поглощение D-RAP; они показаны отдельно.'])
    if result['missing_inputs']: return result
    binary=Path(settings.p533_binary)
    if not binary.is_file() or not Path(settings.p533_data_dir).is_dir():
        result['status']='engine_unavailable'; return result
    at=profile.session_time.astimezone(UTC)
    result['scenario']=dict(year=at.year,month=at.month,hour_utc=at.hour,smoothed_ssn=profile.smoothed_ssn,
        power_w=profile.power_w,bandwidth_hz=profile.bandwidth_hz,required_snr_db=profile.required_snr_db,
        required_reliability_percent=profile.required_reliability_percent,modulation=profile.modulation)
    try:
        with TemporaryDirectory(prefix='ionoscope-p533-') as folder:
            source=Path(folder)/'scenario.in'; output=Path(folder)/'report.csv'
            source.write_text(configuration(profile,settings.p533_data_dir),encoding='utf-8')
            env=dict(os.environ)
            env['LD_LIBRARY_PATH']=str(binary.parent.parent/'lib')+':'+env.get('LD_LIBRARY_PATH','')
            process=await asyncio.create_subprocess_exec(str(binary),'-s','-c',str(source),str(output),
                cwd=folder,env=env,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            try: await asyncio.wait_for(process.communicate(),timeout=12)
            except (TimeoutError,asyncio.CancelledError):
                process.kill(); await process.communicate(); raise
            if process.returncode!=0 or not output.exists() or output.stat().st_size>500_000:
                raise ValueError('P.533 execution failed')
            result['channels']=parse_report(output.read_text(encoding='utf-8'),profile)
        eligible=[r for r in result['channels'] if r['snr_db']>=profile.required_snr_db
            and r['basic_circuit_reliability_percent']>=profile.required_reliability_percent]
        eligible.sort(key=lambda r:(-r['basic_circuit_reliability_percent'],-r['snr_db'],r['frequency_mhz']))
        result['first_channel_in_monthly_scenario_mhz']=eligible[0]['frequency_mhz'] if eligible else None
        result['status']='available'
    except (OSError,ValueError,StopIteration,TimeoutError): result['status']='error'
    return result
